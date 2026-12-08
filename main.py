from dotenv import load_dotenv
# satcfdi para facturación oficial SAT
from decimal import Decimal
from satcfdi.models import Signer
from satcfdi.create.cfd import cfdi40
from satcfdi.create.cfd.cfdi40 import Comprobante, Emisor, Receptor, Concepto, Traslado
from satcfdi.create.cfd.catalogos import RegimenFiscal, UsoCFDI, MetodoPago, Impuesto, TipoFactor

import base64
import os
import io
import re
from pydantic import BaseModel
from fastapi.middleware.cors import CORSMiddleware
import mysql.connector
from fastapi import FastAPI, Query, Body, HTTPException, Depends, status
from typing import Optional, List
import datetime
import calendar
from fastapi.responses import PlainTextResponse, JSONResponse
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from jose import JWTError, jwt
from passlib.context import CryptContext
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import json
import smtplib
from email.mime.text import MIMEText
from fastapi import APIRouter
from twilio.rest import Client
from fastapi import Request
from fastapi import UploadFile, File, Form
from fastapi.staticfiles import StaticFiles


app = FastAPI()

load_dotenv()

SECRET_KEY = os.getenv("SECRET_KEY")
if not SECRET_KEY:
    raise RuntimeError("SECRET_KEY no configurado. Define SECRET_KEY en .env")
ALGORITHM = "HS256"


def get_db_connection():
    return mysql.connector.connect(
        host=os.getenv("DB_HOST", "localhost"),
        user=os.getenv("DB_USER"),
        password=os.getenv("DB_PASSWORD"),
        database=os.getenv("DB_NAME"),
    )


# Rutas que no requieren token (login, health check, verificacion de dominio,
# archivos subidos que se comparten por liga publica con clientes)
_PUBLIC_PATHS = {"/token", "/ok", "/google5bd3c87fea64a137.html"}
_PUBLIC_PREFIXES = ("/uploads/",)

# Key de servicio para llamadas server-to-server (ej. bot de Twilio en Render)
# que no tienen un usuario logueado detras. Header: X-Api-Key.
SERVICE_API_KEY = os.getenv("SERVICE_API_KEY")


@app.middleware("http")
async def require_auth(request: Request, call_next):
    path = request.url.path
    if request.method == "OPTIONS" or path in _PUBLIC_PATHS or path.startswith(_PUBLIC_PREFIXES):
        return await call_next(request)
    if SERVICE_API_KEY and request.headers.get("X-Api-Key") == SERVICE_API_KEY:
        return await call_next(request)
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return JSONResponse(status_code=401, content={"detail": "No autenticado"})
    try:
        jwt.decode(auth_header[7:], SECRET_KEY, algorithms=[ALGORITHM])
    except JWTError:
        return JSONResponse(status_code=401, content={"detail": "Token invalido o expirado"})
    return await call_next(request)


oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/token")


def get_current_user(token: str = Depends(oauth2_scheme)):
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        username: str = payload.get("sub")
        user_id: int = payload.get("user_id")
        token_session_version = payload.get("sv")
        if username is None or user_id is None:
            raise credentials_exception
    except JWTError:
        raise credentials_exception
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute("SELECT session_version FROM usuarios WHERE id = %s", (user_id,))
    row = cursor.fetchone()
    cursor.close()
    db.close()
    if not row or row[0] != token_session_version:
        raise credentials_exception
    return {"username": username, "user_id": user_id}


def get_current_user_or_service(request: Request):
    """Igual que get_current_user pero acepta la service key (X-Api-Key) para
    llamadas server-to-server del bot, que no traen usuario logueado. En ese
    caso devuelve un usuario sintetico ('bot')."""
    if SERVICE_API_KEY and request.headers.get("X-Api-Key") == SERVICE_API_KEY:
        return {"username": "bot", "user_id": 0}
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    auth = request.headers.get("Authorization", "")
    token = auth[7:] if auth.startswith("Bearer ") else None
    if not token:
        raise credentials_exception
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        username = payload.get("sub")
        user_id = payload.get("user_id")
        if username is None or user_id is None:
            raise credentials_exception
    except JWTError:
        raise credentials_exception
    return {"username": username, "user_id": user_id}


def require_admin(current=Depends(get_current_user)):
    """Exige perfil Admin ademas de un token valido. Usar en endpoints que
    puedan otorgar privilegios (gestion de usuarios) o mover inventario
    entre ubicaciones sin registro de quien lo autorizo."""
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT perfil FROM usuarios WHERE id=%s", (current["user_id"],))
    row = cursor.fetchone()
    cursor.close()
    db.close()
    if not row or (row["perfil"] or "").lower() != "admin":
        raise HTTPException(status_code=403, detail="Requiere perfil Admin")
    return current


# Usuarios no-Admin autorizados a mover inventario (transferir/asignar/devolver IMEIs).
USUARIOS_INVENTARIO = {"danieli"}

def require_inventario(current=Depends(get_current_user)):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT username, perfil FROM usuarios WHERE id=%s", (current["user_id"],))
    row = cursor.fetchone()
    cursor.close()
    db.close()
    if not row or ((row["perfil"] or "").lower() != "admin"
                   and (row["username"] or "").lower() not in USUARIOS_INVENTARIO):
        raise HTTPException(status_code=403, detail="Sin permiso de inventario")
    return current


# Helper para construir URL pública consistente
def build_public_url(rel_path: str, request: Request | None = None) -> str:
    import os as _os
    if not rel_path:
        return None
    # Normalizar ruta relativa eliminando prefijos ./
    rel = rel_path.lstrip('./')
    # Asegurar que empiece por uploads/
    if not rel.startswith('uploads/'):
        if rel.startswith('/'):
            rel = rel.lstrip('/')
        if not rel.startswith('uploads/'):
            rel = f"uploads/{rel}"
    base_env = _os.getenv('BASE_URL_UPLOADS', '').strip()
    if not base_env and request is not None:
        # Fallback a base_url de la request solo si no hay var de entorno
        base_env = str(request.base_url)
    if base_env and not base_env.endswith('/'):
        base_env += '/'
    return f"{base_env}{rel}" if base_env else rel

# Permitir CORS para tu frontend
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://albertoprieto.github.io",
        "http://localhost:5173"
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Servir archivos de comprobantes
os.makedirs("uploads", exist_ok=True)
app.mount("/uploads", StaticFiles(directory="uploads"), name="uploads")

@app.on_event("startup")
def crear_tabla_retiros_banco():
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS retiros_banco (
            id INT AUTO_INCREMENT PRIMARY KEY,
            banco VARCHAR(100) NOT NULL,
            monto DECIMAL(12,2) NOT NULL,
            motivo VARCHAR(255) NULL,
            comprobante_path VARCHAR(500) NULL,
            estatus VARCHAR(20) NOT NULL DEFAULT 'pendiente',
            creado_por VARCHAR(100) NULL,
            creado_fecha DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            aprobado_por VARCHAR(100) NULL,
            aprobado_fecha DATETIME NULL
        )
    """)
    # usuario: persona a la que se le atribuye el retiro (distinto de
    # creado_por, que es quien lo capturó en el sistema).
    for _ddl in (
        "ALTER TABLE retiros_banco ADD COLUMN usuario VARCHAR(150) NULL",
        "ALTER TABLE retiros_banco ADD COLUMN orden_manual INT NULL",
    ):
        try:
            cursor.execute(_ddl)
        except Exception:
            pass
    db.commit()
    cursor.close()
    db.close()

@app.on_event("startup")
def crear_tabla_bancos_saldo_inicial():
    """Saldo con el que arranca cada banco al pasar a producción — para no
    tener que inventar movimientos históricos, el saldo mostrado en Bancos
    es este valor + los movimientos ya registrados en el sistema."""
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS bancos_saldo_inicial (
            banco VARCHAR(100) NOT NULL PRIMARY KEY,
            saldo_inicial DECIMAL(12,2) NOT NULL DEFAULT 0,
            actualizado_por VARCHAR(100) NULL,
            actualizado_fecha DATETIME NULL
        )
    """)
    db.commit()
    cursor.close()
    db.close()


@app.on_event("startup")
def crear_tabla_bancos_observaciones():
    """Observaciones libres por fila del estado de cuenta de un banco. Las
    filas vienen de varias tablas (notas, facturas, pagos_nota, ingresos,
    movimientos, retiros), así que se guardan por `clave` = key de la fila
    en el front (p.ej. 'nota-12', 'ingreso-5'), igual que /bancos/reordenar."""
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS bancos_observaciones (
            clave VARCHAR(50) NOT NULL PRIMARY KEY,
            observaciones TEXT NOT NULL,
            actualizado_por VARCHAR(100) NULL,
            actualizado_fecha DATETIME NULL
        )
    """)
    db.commit()
    cursor.close()
    db.close()

@app.on_event("startup")
def crear_tabla_pagos_nota():
    """Pagos adicionales de una nota a un banco distinto del lugar_pago
    principal — una nota puede recibir varios pagos independientes, cada uno
    a su propio banco, sin que tengan que sumar el total de la nota."""
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS pagos_nota (
            id INT AUTO_INCREMENT PRIMARY KEY,
            nota_id INT NOT NULL,
            banco VARCHAR(100) NOT NULL,
            monto DECIMAL(12,2) NOT NULL,
            comprobante_path VARCHAR(500) NULL,
            validado TINYINT(1) NOT NULL DEFAULT 0,
            orden_manual INT NULL,
            creado_por VARCHAR(100) NULL,
            creado_fecha DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    # Desvincular ya no borra el pago: lo deja "suelto" (nota_id=NULL) para
    # poder revincularlo después a la nota correcta, en vez de perderlo.
    for _ddl in (
        "ALTER TABLE pagos_nota MODIFY COLUMN nota_id INT NULL",
        "ALTER TABLE pagos_nota ADD COLUMN nota_id_original INT NULL",
        "ALTER TABLE pagos_nota ADD COLUMN desvinculado_por VARCHAR(100) NULL",
        "ALTER TABLE pagos_nota ADD COLUMN desvinculado_fecha DATETIME NULL",
        "ALTER TABLE pagos_nota ADD INDEX idx_pagos_nota_nota (nota_id)",
    ):
        try:
            cursor.execute(_ddl)
        except Exception:
            pass
    db.commit()
    cursor.close()
    db.close()


@app.on_event("startup")
def crear_tabla_ingresos_banco():
    """Ingreso bancario 'comprobante primero': se sube la evidencia de un
    pago (banco, IMEIs, fecha, datos de rastreo) ANTES de saber a qué nota
    corresponde — flujo inverso al de pagos_nota (que parte de la nota).
    Se liga después a una o varias notas vía ingreso_banco_notas. Ver
    TOLERANCIA_CONCILIACION_PAGOS y POST /ingresos-banco/{id}/asignar-nota
    para la lógica de conciliación."""
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS ingresos_banco (
            id INT AUTO_INCREMENT PRIMARY KEY,
            banco VARCHAR(100) NOT NULL,
            monto DECIMAL(12,2) NOT NULL,
            imeis JSON NOT NULL,
            fecha_transaccion DATE NOT NULL,
            usuario VARCHAR(150) NULL,
            cuenta_origen VARCHAR(50) NULL,
            referencia_comprobante VARCHAR(100) NULL,
            clave_rastreo VARCHAR(50) NULL,
            comprobante_path VARCHAR(500) NOT NULL,
            validado TINYINT(1) NOT NULL DEFAULT 0,
            orden_manual INT NULL,
            creado_por VARCHAR(100) NULL,
            creado_fecha DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    # fecha_transaccion pasó a ser "fecha de whatsapp" (cuándo se avisó el
    # pago); fecha_transaccion_real es la fecha real del movimiento en el
    # banco, opcional.
    for _ddl in (
        "ALTER TABLE ingresos_banco ADD COLUMN fecha_transaccion_real DATE NULL",
        "ALTER TABLE ingresos_banco ADD COLUMN orden_manual INT NULL",
    ):
        try:
            cursor.execute(_ddl)
        except Exception:
            pass
    db.commit()
    cursor.close()
    db.close()


@app.on_event("startup")
def crear_tabla_ingreso_banco_notas():
    """Liga muchos-a-muchos entre ingresos_banco y notas_pago — una sola
    transferencia puede cubrir varias notas/IMEIs, y una nota puede recibir
    de varios ingresos (mismo espíritu que ya permite pagos_nota). Guarda la
    conciliación de cada liga: diferencia = monto_aplicado - saldo pendiente
    de la nota en ese momento; si aplica (ver asignar-nota),
    requiere_justificacion=1 y se exigen conceptos en
    ingreso_banco_notas_conceptos."""
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS ingreso_banco_notas (
            id INT AUTO_INCREMENT PRIMARY KEY,
            ingreso_id INT NOT NULL,
            nota_id INT NOT NULL,
            monto_aplicado DECIMAL(12,2) NOT NULL,
            diferencia DECIMAL(12,2) NOT NULL DEFAULT 0,
            requiere_justificacion TINYINT(1) NOT NULL DEFAULT 0,
            justificacion TEXT NULL,
            creado_por VARCHAR(100) NULL,
            creado_fecha DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_ibn_ingreso (ingreso_id),
            INDEX idx_ibn_nota (nota_id)
        )
    """)
    # El mismo mecanismo de conciliación sirve para facturas: un link apunta a
    # una nota (nota_id) O a una factura (factura_id), nunca a ambas.
    for ddl in (
        "ALTER TABLE ingreso_banco_notas ADD COLUMN factura_id INT NULL",
        "ALTER TABLE ingreso_banco_notas MODIFY COLUMN nota_id INT NULL",
        "ALTER TABLE ingreso_banco_notas ADD INDEX idx_ibn_factura (factura_id)",
    ):
        try:
            cursor.execute(ddl)
        except Exception:
            pass
    db.commit()
    cursor.close()
    db.close()


@app.on_event("startup")
def crear_tabla_ingreso_banco_notas_conceptos():
    """Desglose de la diferencia de un link ingreso↔nota — reemplaza el
    campo `justificacion` de texto libre por N renglones {concepto, monto}
    cuya suma debe cuadrar exacto con |diferencia| (ver validación en
    POST /ingresos-banco/{id}/asignar-nota)."""
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS ingreso_banco_notas_conceptos (
            id INT AUTO_INCREMENT PRIMARY KEY,
            link_id INT NOT NULL,
            concepto VARCHAR(255) NOT NULL,
            monto DECIMAL(12,2) NOT NULL,
            INDEX idx_ibnc_link (link_id)
        )
    """)
    db.commit()
    cursor.close()
    db.close()


@app.on_event("startup")
def crear_tabla_pagos_ppd():
    """Complementos de pago (REP) — obligatorios cuando una factura se
    timbró con MetodoPago=PPD. Una factura puede tener varios (parcialidades),
    cada uno es su propio CFDI tipo 'P' timbrado aparte, referenciando el
    UUID de la factura original."""
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS pagos_ppd (
            id INT AUTO_INCREMENT PRIMARY KEY,
            factura_id INT NOT NULL,
            fecha_pago DATE NOT NULL,
            forma_pago VARCHAR(5) NOT NULL,
            monto DECIMAL(12,2) NOT NULL,
            numero_operacion VARCHAR(50) NULL,
            saldo_anterior DECIMAL(12,2) NOT NULL,
            saldo_insoluto DECIMAL(12,2) NOT NULL,
            parcialidad INT NOT NULL,
            status VARCHAR(20) NOT NULL DEFAULT 'Timbrando',
            facturapi_invoice_id VARCHAR(50) NULL,
            cfdi_uuid VARCHAR(36) NULL,
            cfdi_xml_path VARCHAR(255) NULL,
            cfdi_pdf_path VARCHAR(255) NULL,
            ultimo_error_timbrado TEXT NULL,
            ultimo_error_timbrado_fecha DATETIME NULL,
            registrado_por VARCHAR(100) NULL,
            fecha_registro DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_pagos_ppd_factura (factura_id)
        )
    """)
    db.commit()
    cursor.close()
    db.close()



class Producto(BaseModel):
    ClaveProdServ: str
    ClaveUnidad: str
    Unidad: str
    Descripcion: str
    ValorUnitario: float
    Importe: float
    Cantidad: float

class FacturaRequest(BaseModel):
    nombre_cliente: str
    rfc_cliente: str
    uso_cfdi: str
    productos: list[Producto]
    metodo_pago: str
    forma_pago: str
    total: float
    serie: Optional[str] = "A"
    folio: Optional[str] = None
    domicilio_fiscal_receptor: Optional[str] = None
    regimen_fiscal_receptor: Optional[str] = None

# RFC genérico que el SAT reserva para ventas a público en general
RFC_PUBLICO_GENERAL = "XAXX010101000"

EMAIL_REGEX = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


def _validar_correo_cliente(correo: Optional[str]) -> None:
    """El correo del cliente es el único canal para entregarle el CFDI —
    si viene, debe tener forma de correo válida (no basta con 'no vacío')."""
    if correo and not EMAIL_REGEX.match(correo.strip()):
        raise HTTPException(status_code=400, detail=f"Correo inválido: '{correo}'")


def _sw_base_url(pac_env: str) -> str:
    return "https://services.test.sw.com.mx" if pac_env.upper() == "TEST" else "https://services.sw.com.mx"


def _sw_authenticate(sw_base: str, pac_user: str, pac_pass: str) -> str:
    import requests
    try:
        auth_resp = requests.post(
            f"{sw_base}/v2/security/authenticate",
            json={"user": pac_user, "password": pac_pass},
            headers={"Content-Type": "application/json"},
            timeout=20,
        )
        auth_data = auth_resp.json()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Error conectando con SW (auth): {e}")
    if auth_data.get("status") != "success":
        raise HTTPException(status_code=502, detail=f"Error al autenticar con SW: {auth_data.get('message') or auth_data}")
    return auth_data["data"]["token"]


def _sw_cancelar_cfdi(uuid_: str, motivo: str, folio_sustitucion: str = None) -> dict:
    """Cancela un CFDI ya timbrado ante el SAT vía SW Sapien (método CSD)."""
    import requests

    RFC = os.getenv("CSD_RFC", "RAQÑ7701212M3")
    PAC_USER = os.getenv("PAC_USER")
    PAC_PASS = os.getenv("PAC_PASS")
    PAC_ENV = os.getenv("PAC_ENV", "TEST")
    sw_base = _sw_base_url(PAC_ENV)

    if not (PAC_USER and PAC_PASS):
        raise HTTPException(status_code=500, detail="PAC no configurado (PAC_USER/PAC_PASS)")

    token = _sw_authenticate(sw_base, PAC_USER, PAC_PASS)

    cancel_url = f"{sw_base}/cfdi33/cancel/{RFC}/{uuid_}/{motivo}"
    if motivo == "01":
        cancel_url += f"/{folio_sustitucion}"

    try:
        cancel_resp = requests.post(
            cancel_url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=30,
        )
        cancel_data = cancel_resp.json()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Error conectando con SW (cancelación): {e}")
    if cancel_data.get("status") != "success":
        raise HTTPException(status_code=502, detail=f"Error al cancelar con SW: {cancel_data.get('message') or cancel_data.get('messageDetail') or cancel_data}")

    estatus = (cancel_data.get("data", {}).get("uuid", {}) or {}).get(uuid_.upper()) \
        or (cancel_data.get("data", {}).get("uuid", {}) or {}).get(uuid_)

    acuse_xml_path = None
    acuse_b64 = (cancel_data.get("data", {}) or {}).get("acuse")
    if acuse_b64:
        try:
            import base64
            folder = os.path.join("uploads", "facturas")
            os.makedirs(folder, exist_ok=True)
            acuse_xml_path = os.path.join(folder, f"{uuid_}_acuse_cancelacion.xml").replace("\\", "/")
            with open(acuse_xml_path, "wb") as f:
                f.write(base64.b64decode(acuse_b64))
        except Exception:
            acuse_xml_path = None

    return {"estatus": estatus, "acuse_xml_path": acuse_xml_path, "acuse_pdf_path": None}


def _sw_construir_y_timbrar_cfdi(nombre_cliente, rfc_cliente, uso_cfdi, metodo_pago, forma_pago,
                               productos, serie="A", folio=None,
                               domicilio_fiscal_receptor=None, regimen_fiscal_receptor=None):
    """Arma el CFDI 4.0 en JSON y lo timbra con el servicio 'Emision Timbrado JSON' de SW Sapien.
    SW sella el comprobante server-side usando el CSD que el usuario haya cargado en su cuenta SW
    (portal ADT), por lo que Sello/Certificado/NoCertificado van vacios. Devuelve uuid + rutas de
    xml/pdf guardados."""
    import requests
    from satcfdi.cfdi import CFDI
    from satcfdi.render import pdf_write

    RFC = os.getenv("CSD_RFC", "RAQÑ7701212M3")
    RAZON_SOCIAL = os.getenv("CSD_RAZON_SOCIAL", "Empresa de Pruebas")
    REGIMEN_FISCAL_EMISOR = os.getenv("CSD_REGIMEN_FISCAL", "601")
    LUGAR_EXPEDICION = os.getenv("CSD_LUGAR_EXPEDICION", "64000")

    PAC_USER = os.getenv("PAC_USER")
    PAC_PASS = os.getenv("PAC_PASS")
    PAC_ENV = os.getenv("PAC_ENV", "TEST")
    sw_base = _sw_base_url(PAC_ENV)

    if not (PAC_USER and PAC_PASS):
        raise HTTPException(status_code=500, detail="PAC no configurado (PAC_USER/PAC_PASS)")

    # El SAT exige datos fijos cuando se factura al RFC genérico de público en general.
    # DomicilioFiscalReceptor debe ser igual a LugarExpedicion (regla CFDI40149).
    if rfc_cliente == RFC_PUBLICO_GENERAL:
        uso_cfdi = "S01"
        domicilio_receptor = LUGAR_EXPEDICION
        regimen_receptor = "616"
    else:
        domicilio_receptor = domicilio_fiscal_receptor or LUGAR_EXPEDICION
        regimen_receptor = regimen_fiscal_receptor or REGIMEN_FISCAL_EMISOR

    conceptos_json = []
    subtotal = Decimal("0")
    total_iva = Decimal("0")
    for p in productos:
        cantidad = Decimal(str(p.Cantidad))
        valor_unitario = Decimal(str(p.ValorUnitario))
        importe = (cantidad * valor_unitario).quantize(Decimal("0.01"))
        iva = (importe * Decimal("0.16")).quantize(Decimal("0.01"))
        subtotal += importe
        total_iva += iva
        conceptos_json.append({
            "ClaveProdServ": p.ClaveProdServ,
            "Cantidad": str(cantidad),
            "ClaveUnidad": p.ClaveUnidad,
            "Unidad": p.Unidad,
            "Descripcion": p.Descripcion,
            "ValorUnitario": str(valor_unitario),
            "Importe": str(importe),
            "Descuento": "0.00",
            "ObjetoImp": "02",
            "Impuestos": {
                "Traslados": [{
                    "Base": str(importe),
                    "Importe": str(iva),
                    "Impuesto": "002",
                    "TasaOCuota": "0.160000",
                    "TipoFactor": "Tasa"
                }]
            }
        })

    total = subtotal + total_iva

    comprobante_json = {
        "Version": "4.0",
        "FormaPago": forma_pago,
        "Serie": serie or "A",
        "Folio": folio or str(int(datetime.utcnow().timestamp())),
        "Fecha": datetime.now(ZoneInfo("America/Mexico_City")).strftime("%Y-%m-%dT%H:%M:%S"),
        "Sello": "",
        "NoCertificado": "",
        "Certificado": "",
        "SubTotal": str(subtotal),
        "Descuento": "0.00",
        "Moneda": "MXN",
        "TipoCambio": "1",
        "Total": str(total),
        "TipoDeComprobante": "I",
        "Exportacion": "01",
        "MetodoPago": metodo_pago,
        "LugarExpedicion": LUGAR_EXPEDICION,
        "Emisor": {
            "Rfc": RFC,
            "Nombre": RAZON_SOCIAL,
            "RegimenFiscal": REGIMEN_FISCAL_EMISOR
        },
        "Receptor": {
            "Rfc": rfc_cliente,
            "Nombre": nombre_cliente,
            "DomicilioFiscalReceptor": domicilio_receptor,
            "RegimenFiscalReceptor": regimen_receptor,
            "UsoCFDI": uso_cfdi
        },
        "Conceptos": conceptos_json,
        "Impuestos": {
            "TotalImpuestosTrasladados": str(total_iva),
            "Traslados": [{
                "Base": str(subtotal),
                "Importe": str(total_iva),
                "Impuesto": "002",
                "TasaOCuota": "0.160000",
                "TipoFactor": "Tasa"
            }]
        }
    }

    token = _sw_authenticate(sw_base, PAC_USER, PAC_PASS)

    try:
        stamp_resp = requests.post(
            f"{sw_base}/v3/cfdi33/issue/json/v4",
            data=json.dumps(comprobante_json),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/jsontoxml",
            },
            timeout=30,
        )
        stamp_data = stamp_resp.json()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Error conectando con SW (timbrado): {e}")
    if stamp_data.get("status") != "success":
        raise HTTPException(status_code=502, detail=f"Error al timbrar con SW: {stamp_data.get('message') or stamp_data.get('messageDetail') or stamp_data}")

    data = stamp_data["data"]
    uuid_ = data["uuid"]
    xml_bytes = data["cfdi"].encode("utf-8")
    stamped_cfdi = CFDI.from_string(xml_bytes)

    folder = os.path.join("uploads", "facturas")
    os.makedirs(folder, exist_ok=True)
    xml_path = os.path.join(folder, f"{uuid_}.xml")
    with open(xml_path, "wb") as f:
        f.write(xml_bytes)

    pdf_path = os.path.join(folder, f"{uuid_}.pdf")
    pdf_write([stamped_cfdi], pdf_path)
    with open(pdf_path, "rb") as f:
        pdf_bytes = f.read()

    # Datos del Timbre Fiscal Digital, para el PDF con branding propio (no el de satcfdi)
    fecha_certificacion = None
    no_certificado_sat = None
    rfc_pac = None
    try:
        import xml.etree.ElementTree as ET
        root = ET.fromstring(xml_bytes)
        tfd = root.find('.//{http://www.sat.gob.mx/TimbreFiscalDigital}TimbreFiscalDigital')
        if tfd is not None:
            fecha_certificacion = tfd.get('FechaTimbrado')
            no_certificado_sat = tfd.get('NoCertificadoSAT')
            rfc_pac = tfd.get('RfcProvCertif')
    except Exception:
        pass

    return {
        "uuid": uuid_,
        "xml_bytes": xml_bytes,
        "pdf_bytes": pdf_bytes,
        "xml_path": xml_path,
        "pdf_path": pdf_path,
        "fecha_certificacion": fecha_certificacion,
        "no_certificado_sat": no_certificado_sat,
        "rfc_pac": rfc_pac,
    }


def _extraer_tfd(xml_bytes: bytes):
    """TimbreFiscalDigital del XML timbrado — mismo formato sin importar el PAC."""
    try:
        import xml.etree.ElementTree as ET
        root = ET.fromstring(xml_bytes)
        tfd = root.find('.//{http://www.sat.gob.mx/TimbreFiscalDigital}TimbreFiscalDigital')
        if tfd is not None:
            return tfd.get('FechaTimbrado'), tfd.get('NoCertificadoSAT'), tfd.get('RfcProvCertif')
    except Exception:
        pass
    return None, None, None


def _fiscalapi_base_url() -> str:
    return "https://live.fiscalapi.com" if os.getenv("FISCALAPI_ENV", "TEST").upper() == "LIVE" else "https://test.fiscalapi.com"


def _fiscalapi_headers() -> dict:
    api_key = os.getenv("FISCALAPI_API_KEY")
    tenant_key = os.getenv("FISCALAPI_TENANT_KEY")
    if not (api_key and tenant_key):
        raise HTTPException(status_code=500, detail="FiscalAPI no configurado (FISCALAPI_API_KEY/FISCALAPI_TENANT_KEY)")
    return {
        "X-API-KEY": api_key,
        "X-TENANT-KEY": tenant_key,
        "X-TIME-ZONE": "America/Mexico_City",
        "Content-Type": "application/json",
    }


def _fiscalapi_csd_credentials() -> list:
    """Lee el CSD (.cer/.key) de disco y lo manda en base64 en cada timbrado
    ("by values") — la alternativa por referencia (subir el CSD una sola vez
    a FiscalAPI y solo reusar un id) no se implementó todavía: el endpoint
    POST /api/v4/people de su documentación trae campos de cuenta de usuario
    (email/password) que no confirmamos que sea el flujo correcto para un
    emisor — mejor no adivinar con certificados reales. Retomar esto en
    cuanto haya credenciales de sandbox para probarlo de verdad."""
    cer_path = os.getenv("FISCALAPI_CSD_CER_PATH")
    key_path = os.getenv("FISCALAPI_CSD_KEY_PATH")
    password = os.getenv("FISCALAPI_CSD_PASSWORD")
    if not (cer_path and key_path and password):
        raise HTTPException(
            status_code=500,
            detail="CSD de FiscalAPI no configurado (FISCALAPI_CSD_CER_PATH/FISCALAPI_CSD_KEY_PATH/FISCALAPI_CSD_PASSWORD)"
        )
    try:
        with open(cer_path, "rb") as f:
            cer_b64 = base64.b64encode(f.read()).decode("utf-8")
        with open(key_path, "rb") as f:
            key_b64 = base64.b64encode(f.read()).decode("utf-8")
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"No se pudo leer el CSD de FiscalAPI: {e}")
    return [
        {"base64File": cer_b64, "fileType": 0, "password": password},
        {"base64File": key_b64, "fileType": 1, "password": password},
    ]


def _fiscalapi_construir_y_timbrar_cfdi(nombre_cliente, rfc_cliente, uso_cfdi, metodo_pago, forma_pago,
                                         productos, serie="A", folio=None,
                                         domicilio_fiscal_receptor=None, regimen_fiscal_receptor=None):
    """Arma el CFDI 4.0 y lo timbra con FiscalAPI (modo 'by values' — emisor,
    receptor y conceptos van completos en cada request, sin registrar nada
    de antemano). Mismo shape de retorno que la versión de SW, para que
    facturar()/timbrar_factura_pago() no necesiten cambiar."""
    import requests
    from satcfdi.cfdi import CFDI
    from satcfdi.render import pdf_write

    RFC = os.getenv("CSD_RFC", "RAQÑ7701212M3")
    RAZON_SOCIAL = os.getenv("CSD_RAZON_SOCIAL", "Empresa de Pruebas")
    REGIMEN_FISCAL_EMISOR = os.getenv("CSD_REGIMEN_FISCAL", "601")
    LUGAR_EXPEDICION = os.getenv("CSD_LUGAR_EXPEDICION", "64000")

    if rfc_cliente == RFC_PUBLICO_GENERAL:
        uso_cfdi = "S01"
        domicilio_receptor = LUGAR_EXPEDICION
        regimen_receptor = "616"
    else:
        domicilio_receptor = domicilio_fiscal_receptor or LUGAR_EXPEDICION
        regimen_receptor = regimen_fiscal_receptor or REGIMEN_FISCAL_EMISOR

    items = []
    for p in productos:
        items.append({
            "itemCode": p.ClaveProdServ,
            "quantity": p.Cantidad,
            "unitOfMeasurementCode": p.ClaveUnidad,
            "description": p.Descripcion,
            "unitPrice": p.ValorUnitario,
            "taxObjectCode": "02",
            "discount": 0,
            "itemTaxes": [{"taxCode": "002", "taxTypeCode": "Tasa", "taxRate": 0.16, "taxFlagCode": "T"}],
        })

    payload = {
        "versionCode": "4.0",
        "series": serie or "A",
        "date": datetime.now(ZoneInfo("America/Mexico_City")).strftime("%Y-%m-%dT%H:%M:%S"),
        "paymentFormCode": forma_pago,
        "paymentMethodCode": metodo_pago,
        "currencyCode": "MXN",
        "typeCode": "I",
        "expeditionZipCode": LUGAR_EXPEDICION,
        "exchangeRate": 1,
        "exportCode": "01",
        "issuer": {
            "tin": RFC,
            "legalName": RAZON_SOCIAL,
            "taxRegimeCode": REGIMEN_FISCAL_EMISOR,
            "taxCredentials": _fiscalapi_csd_credentials(),
        },
        "recipient": {
            "tin": rfc_cliente,
            "legalName": nombre_cliente,
            "zipCode": domicilio_receptor,
            "taxRegimeCode": regimen_receptor,
            "cfdiUseCode": uso_cfdi,
        },
        "items": items,
    }
    if folio:
        payload["folio"] = folio

    try:
        resp = requests.post(
            f"{_fiscalapi_base_url()}/api/v4/invoices",
            json=payload,
            headers=_fiscalapi_headers(),
            timeout=30,
        )
        resp_data = resp.json()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Error conectando con FiscalAPI (timbrado): {e}")
    if not resp.ok:
        raise HTTPException(status_code=502, detail=f"Error al timbrar con FiscalAPI: {resp_data.get('message') or resp_data}")

    data = resp_data.get("data", resp_data)
    uuid_ = data["uuid"]
    xml_bytes = base64.b64decode(data["invoiceBase64"])
    stamped_cfdi = CFDI.from_string(xml_bytes)

    folder = os.path.join("uploads", "facturas")
    os.makedirs(folder, exist_ok=True)
    xml_path = os.path.join(folder, f"{uuid_}.xml")
    with open(xml_path, "wb") as f:
        f.write(xml_bytes)

    pdf_path = os.path.join(folder, f"{uuid_}.pdf")
    pdf_write([stamped_cfdi], pdf_path)
    with open(pdf_path, "rb") as f:
        pdf_bytes = f.read()

    fecha_certificacion, no_certificado_sat, rfc_pac = _extraer_tfd(xml_bytes)

    return {
        "uuid": uuid_,
        "xml_bytes": xml_bytes,
        "pdf_bytes": pdf_bytes,
        "xml_path": xml_path,
        "pdf_path": pdf_path,
        "fecha_certificacion": fecha_certificacion,
        "no_certificado_sat": no_certificado_sat,
        "rfc_pac": rfc_pac,
    }


def _facturapi_base_url() -> str:
    return os.getenv("FACTURAPI_BASE_URL", "https://www.facturapi.io/v2").strip().rstrip("/")


def _facturapi_headers() -> dict:
    api_key = os.getenv("FACTURAPI_API_KEY")
    if not api_key:
        raise HTTPException(status_code=500, detail="Facturapi no configurado (FACTURAPI_API_KEY)")
    return {"Authorization": f"Bearer {api_key}"}


# ── Clientes de Facturapi (recurso /customers, separado de /invoices) ──
# Da de alta al cliente en Facturapi desde que se captura en nuestro CRM, sin
# esperar a la primera factura — así se puede mandar la liga de auto-captura
# (email-edit-link) y dejar que el cliente mismo corrija/complete su RFC,
# domicilio y régimen fiscal antes de que nosotros necesitemos timbrarle nada.

def _facturapi_mapear_cliente(nombre, rfc=None, regimen_fiscal=None, codigo_postal=None, correo=None, telefono=None) -> dict:
    """Mapea un cliente del CRM al payload de Facturapi /customers.

    tax_id, tax_system y address.zip son OBLIGATORIOS los tres para Facturapi
    sin importar si el cliente ya tiene o no sus datos fiscales reales
    (confirmado probando en vivo contra la API: omitir cualquiera de los tres
    regresa 'campo requerido', nunca se puede crear un cliente "vacío").
    Si el cliente todavía no tiene RFC/régimen capturado se manda el RFC
    genérico de público en general (mismo placeholder que ya usa el resto
    del sistema, ver RFC_PUBLICO_GENERAL) — el cliente lo corrige después
    vía la liga de auto-captura. El CP usa el del cliente o, si no lo tiene,
    el de la propia empresa (CSD_LUGAR_EXPEDICION) como placeholder."""
    campos = {"legal_name": nombre}
    if correo: campos["email"] = correo
    if telefono: campos["phone"] = telefono
    rfc_norm = (rfc or "").strip().upper() or None
    campos["tax_id"] = rfc_norm if (rfc_norm and regimen_fiscal) else RFC_PUBLICO_GENERAL
    campos["tax_system"] = regimen_fiscal if (rfc_norm and regimen_fiscal) else "616"
    campos["address"] = {"zip": codigo_postal or os.getenv("CSD_LUGAR_EXPEDICION", "64000")}
    return campos


def _facturapi_crear_cliente(campos: dict) -> dict:
    import requests
    try:
        resp = requests.post(f"{_facturapi_base_url()}/customers", json=campos, headers=_facturapi_headers(), timeout=30)
        data = resp.json()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Error conectando con Facturapi (crear cliente): {e}")
    if not resp.ok:
        detalle = data.get('message') or data
        raise HTTPException(status_code=502, detail=f"Error al crear cliente en Facturapi: {detalle}")
    return data


def _facturapi_obtener_cliente(facturapi_id: str) -> dict:
    """GET /customers/{id} — trae el estado actual del cliente en Facturapi,
    incluyendo lo que el propio cliente haya corregido vía la liga de
    auto-captura (self-service). Se usa para reflejar esos datos de vuelta
    en el CRM, que de otro modo se queda con el placeholder de alta."""
    import requests
    resp = requests.get(f"{_facturapi_base_url()}/customers/{facturapi_id}", headers=_facturapi_headers(), timeout=30)
    if not resp.ok:
        raise HTTPException(status_code=502, detail=f"No se pudo obtener el cliente de Facturapi: HTTP {resp.status_code}")
    return resp.json()


def _facturapi_actualizar_cliente(facturapi_id: str, campos: dict) -> dict:
    import requests
    try:
        resp = requests.put(f"{_facturapi_base_url()}/customers/{facturapi_id}", json=campos, headers=_facturapi_headers(), timeout=30)
        data = resp.json()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Error conectando con Facturapi (actualizar cliente): {e}")
    if not resp.ok:
        detalle = data.get('message') or data
        raise HTTPException(status_code=502, detail=f"Error al actualizar cliente en Facturapi: {detalle}")
    return data


def _facturapi_enviar_liga_edicion(facturapi_id: str) -> dict:
    """POST /customers/{id}/email-edit-link — Facturapi le manda un correo al
    cliente con una liga hospedada por ellos donde captura/corrige sus propios
    datos fiscales (RFC, domicilio, régimen). Resuelve el problema recurrente
    de que nosotros tengamos que adivinar o perseguir esos datos."""
    import requests
    try:
        resp = requests.post(f"{_facturapi_base_url()}/customers/{facturapi_id}/email-edit-link", headers=_facturapi_headers(), timeout=30)
        data = resp.json() if resp.content else {}
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Error conectando con Facturapi (liga de edición): {e}")
    if not resp.ok:
        detalle = data.get('message') or data
        raise HTTPException(status_code=502, detail=f"Error al enviar la liga de edición: {detalle}")
    return data


def _facturapi_validar_info_fiscal(facturapi_id: str) -> dict:
    """GET /customers/{id}/tax-info-validation — checa contra el SAT si el
    RFC/régimen/domicilio guardados en Facturapi para este cliente son válidos."""
    import requests
    try:
        resp = requests.get(f"{_facturapi_base_url()}/customers/{facturapi_id}/tax-info-validation", headers=_facturapi_headers(), timeout=30)
        data = resp.json() if resp.content else {}
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Error conectando con Facturapi (validación fiscal): {e}")
    if not resp.ok:
        detalle = data.get('message') or data
        raise HTTPException(status_code=502, detail=f"Error al validar información fiscal: {detalle}")
    return data


def _facturapi_crear_borrador(nombre_cliente, rfc_cliente, uso_cfdi, metodo_pago, forma_pago,
                               productos, serie="A", folio=None,
                               domicilio_fiscal_receptor=None, regimen_fiscal_receptor=None,
                               facturapi_customer_id=None):
    """Crea el borrador (status='draft') en Facturapi — no timbra, no toca al
    SAT. Sirve para previsualizar el PDF antes de timbrar. El CSD
    vive en el dashboard de Facturapi (Organización > Certificados), nunca
    se manda aquí.

    Si el cliente ya está dado de alta en Facturapi (facturapi_customer_id,
    ver /clientes/{id}/facturapi/sincronizar) se referencia por id en vez de
    mandar los datos fiscales inline — así el borrador siempre usa lo último
    que el propio cliente confirmó vía la liga de auto-captura, no nuestra
    copia local (que puede estar vieja o mal tecleada)."""
    import requests

    LUGAR_EXPEDICION = os.getenv("CSD_LUGAR_EXPEDICION", "64000")

    if rfc_cliente == RFC_PUBLICO_GENERAL:
        uso_cfdi = "S01"
        domicilio_receptor = LUGAR_EXPEDICION
        regimen_receptor = "616"
    else:
        domicilio_receptor = domicilio_fiscal_receptor or LUGAR_EXPEDICION
        regimen_receptor = regimen_fiscal_receptor or os.getenv("CSD_REGIMEN_FISCAL", "601")

    items = [
        {
            "quantity": p.Cantidad,
            "product": {
                "description": p.Descripcion,
                "product_key": p.ClaveProdServ,
                "unit_key": p.ClaveUnidad,
                "unit_name": p.Unidad,
                "price": float(p.ValorUnitario),
                "tax_included": False,
                "taxability": "02",
                "taxes": [{"type": "IVA", "rate": 0.16}],
            }
        } for p in productos
    ]

    if facturapi_customer_id and rfc_cliente != RFC_PUBLICO_GENERAL:
        customer_field = facturapi_customer_id
    else:
        customer_field = {
            "legal_name": nombre_cliente,
            "tax_id": rfc_cliente,
            "tax_system": regimen_receptor,
            "address": {"zip": domicilio_receptor},
        }

    payload = {
        "customer": customer_field,
        "items": items,
        "use": uso_cfdi,
        "payment_form": forma_pago,
        "payment_method": metodo_pago,
        "type": "I",
        "series": serie or "A",
        "status": "draft",
    }
    if folio:
        try:
            payload["folio_number"] = int(folio)
        except (TypeError, ValueError):
            pass

    try:
        draft_resp = requests.post(
            f"{_facturapi_base_url()}/invoices",
            json=payload,
            headers=_facturapi_headers(),
            timeout=30,
        )
        draft_data = draft_resp.json()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Error conectando con Facturapi (borrador): {e}")
    if not draft_resp.ok:
        detalle = draft_data.get('message') or draft_data
        if draft_data.get('errors'):
            detalle = f"{detalle} — {draft_data['errors']}"
        raise HTTPException(status_code=502, detail=f"Error al crear el borrador en Facturapi: {detalle}")

    return {
        "draft_id": draft_data["id"],
        "is_ready_to_stamp": draft_data.get("is_ready_to_stamp", True),
        "uso_cfdi": uso_cfdi,
        "domicilio_receptor": domicilio_receptor,
        "regimen_receptor": regimen_receptor,
    }


def _facturapi_obtener_pdf_borrador(draft_id: str) -> bytes:
    """PDF de un borrador sin timbrar — Facturapi lo genera aunque el
    borrador todavía no se haya mandado al SAT (para revisión previa)."""
    import requests
    resp = requests.get(f"{_facturapi_base_url()}/invoices/{draft_id}/pdf", headers=_facturapi_headers(), timeout=30)
    if not resp.ok:
        raise HTTPException(status_code=502, detail=f"No se pudo obtener el PDF del borrador: HTTP {resp.status_code}")
    return resp.content


def _facturapi_timbrar_borrador(draft_id: str) -> dict:
    """Timbra un borrador ya existente (POST /invoices/{id}/stamp) y baja XML/PDF."""
    import requests
    from satcfdi.cfdi import CFDI
    from satcfdi.render import pdf_write

    try:
        stamp_resp = requests.post(
            f"{_facturapi_base_url()}/invoices/{draft_id}/stamp",
            headers=_facturapi_headers(),
            timeout=30,
        )
        resp_data = stamp_resp.json()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Error conectando con Facturapi (timbrado): {e}")
    if not stamp_resp.ok:
        detalle = resp_data.get('message') or resp_data
        if resp_data.get('errors'):
            detalle = f"{detalle} — {resp_data['errors']}"
        raise HTTPException(status_code=502, detail=f"Error al timbrar con Facturapi: {detalle}")

    uuid_ = resp_data["uuid"]

    xml_resp = requests.get(f"{_facturapi_base_url()}/invoices/{draft_id}/xml", headers=_facturapi_headers(), timeout=30)
    if not xml_resp.ok:
        raise HTTPException(status_code=502, detail=f"Timbrado ok pero no se pudo descargar el XML de Facturapi: HTTP {xml_resp.status_code}")
    xml_bytes = xml_resp.content
    stamped_cfdi = CFDI.from_string(xml_bytes)

    folder = os.path.join("uploads", "facturas")
    os.makedirs(folder, exist_ok=True)
    xml_path = os.path.join(folder, f"{uuid_}.xml")
    with open(xml_path, "wb") as f:
        f.write(xml_bytes)

    pdf_path = os.path.join(folder, f"{uuid_}.pdf")
    pdf_resp = requests.get(f"{_facturapi_base_url()}/invoices/{draft_id}/pdf", headers=_facturapi_headers(), timeout=30)
    if pdf_resp.ok:
        pdf_bytes = pdf_resp.content
        with open(pdf_path, "wb") as f:
            f.write(pdf_bytes)
    else:
        # Fallback: generar el PDF nosotros con satcfdi, igual que SW/FiscalAPI,
        # si la descarga directa del PDF de Facturapi falla.
        pdf_write([stamped_cfdi], pdf_path)
        with open(pdf_path, "rb") as f:
            pdf_bytes = f.read()

    fecha_certificacion, no_certificado_sat, rfc_pac = _extraer_tfd(xml_bytes)

    return {
        "uuid": uuid_,
        "xml_bytes": xml_bytes,
        "pdf_bytes": pdf_bytes,
        "xml_path": xml_path,
        "pdf_path": pdf_path,
        "fecha_certificacion": fecha_certificacion,
        "no_certificado_sat": no_certificado_sat,
        "rfc_pac": rfc_pac,
    }


def _facturapi_crear_y_timbrar_rep(customer_id: str, uuid_factura: str, parcialidad: int,
                                    saldo_anterior: float, monto: float, fecha_pago: str,
                                    forma_pago: str, numero_operacion: Optional[str] = None) -> dict:
    """Crea y timbra en un solo paso un CFDI de Pago (REP/Complemento de
    Pago) en Facturapi — obligatorio cuando el CFDI original se emitió con
    MetodoPago=PPD. Referencia la factura original por UUID (related
    document), nunca por nuestro id interno, para que el SAT ligue
    correctamente el pago con su ingreso.

    Sigue el esquema documentado por Facturapi para POST /v2/invoices con
    type='P' y complements[].type='pago'. Si Facturapi cambia ese contrato,
    el mensaje de error de aquí queda visible tal cual en
    ultimo_error_timbrado (mismo mecanismo que timbrar_factura_pago) — no se
    pierde en logs."""
    import requests
    from satcfdi.cfdi import CFDI
    from satcfdi.render import pdf_write

    # Facturapi asume IVA 16% en todos los conceptos (mismo criterio que
    # _facturapi_mapear_cliente/_facturapi_crear_borrador al armar la
    # factura original) — la base gravable de este abono se deriva del
    # monto cobrado, no del total de la factura.
    base_gravable = round(monto / 1.16, 2)
    payload = {
        "customer": customer_id,
        "type": "P",
        "complements": [{
            "type": "pago",
            "data": [{
                "date": fecha_pago,
                "payment_form": forma_pago,
                "currency": "MXN",
                "related_documents": [{
                    "uuid": uuid_factura,
                    "installment": parcialidad,
                    "last_balance": round(saldo_anterior, 2),
                    "amount": round(monto, 2),
                    "taxes": [{"base": base_gravable, "type": "IVA", "rate": 0.16}],
                }],
            }],
        }],
    }
    if numero_operacion:
        payload["complements"][0]["data"][0]["operation_number"] = numero_operacion

    try:
        resp = requests.post(f"{_facturapi_base_url()}/invoices", json=payload, headers=_facturapi_headers(), timeout=30)
        resp_data = resp.json()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Error conectando con Facturapi (complemento de pago): {e}")
    if not resp.ok:
        detalle = resp_data.get('message') or resp_data
        if resp_data.get('errors'):
            detalle = f"{detalle} — {resp_data['errors']}"
        raise HTTPException(status_code=502, detail=f"Error al timbrar el complemento de pago con Facturapi: {detalle}")

    invoice_id = resp_data["id"]
    uuid_ = resp_data["uuid"]

    xml_resp = requests.get(f"{_facturapi_base_url()}/invoices/{invoice_id}/xml", headers=_facturapi_headers(), timeout=30)
    if not xml_resp.ok:
        raise HTTPException(status_code=502, detail=f"El REP se timbró pero no se pudo descargar el XML: HTTP {xml_resp.status_code}")
    xml_bytes = xml_resp.content

    folder = os.path.join("uploads", "facturas", "rep")
    os.makedirs(folder, exist_ok=True)
    xml_path = os.path.join(folder, f"{uuid_}.xml")
    with open(xml_path, "wb") as f:
        f.write(xml_bytes)

    pdf_path = os.path.join(folder, f"{uuid_}.pdf")
    pdf_resp = requests.get(f"{_facturapi_base_url()}/invoices/{invoice_id}/pdf", headers=_facturapi_headers(), timeout=30)
    if pdf_resp.ok:
        with open(pdf_path, "wb") as f:
            f.write(pdf_resp.content)
    else:
        stamped_cfdi = CFDI.from_string(xml_bytes)
        pdf_write([stamped_cfdi], pdf_path)

    return {
        "facturapi_invoice_id": invoice_id,
        "uuid": uuid_,
        "xml_path": xml_path,
        "pdf_path": pdf_path,
    }


def _facturapi_descargar_acuse_cancelacion(invoice_id: str):
    """Descarga y guarda el acuse de cancelación (XML+PDF) de un CFDI ya
    aceptado como cancelado por el SAT en Facturapi. Devuelve (xml_path, pdf_path);
    cualquiera puede salir None si el acuse todavía no está listo (p.ej. SAT
    sigue verificando) — no es fatal, se puede reintentar después."""
    import requests

    folder = os.path.join("uploads", "facturas")
    os.makedirs(folder, exist_ok=True)

    xml_path = None
    pdf_path = None
    try:
        xml_resp = requests.get(
            f"{_facturapi_base_url()}/invoices/{invoice_id}/cancellation_receipt/xml",
            headers=_facturapi_headers(), timeout=30,
        )
        if xml_resp.ok:
            xml_path = os.path.join(folder, f"{invoice_id}_acuse_cancelacion.xml").replace("\\", "/")
            with open(xml_path, "wb") as f:
                f.write(xml_resp.content)
    except Exception:
        pass
    try:
        pdf_resp = requests.get(
            f"{_facturapi_base_url()}/invoices/{invoice_id}/cancellation_receipt/pdf",
            headers=_facturapi_headers(), timeout=30,
        )
        if pdf_resp.ok:
            pdf_path = os.path.join(folder, f"{invoice_id}_acuse_cancelacion.pdf").replace("\\", "/")
            with open(pdf_path, "wb") as f:
                f.write(pdf_resp.content)
    except Exception:
        pass
    return xml_path, pdf_path


def _facturapi_verificar_cancelacion(invoice_id: str) -> str:
    """Vuelve a preguntarle a Facturapi el estatus de cancelación de un CFDI
    (útil cuando quedó en 'pending'/'verifying' al momento de cancelar,
    ya que el SAT puede tardar en resolverla)."""
    import requests
    resp = requests.get(f"{_facturapi_base_url()}/invoices/{invoice_id}", headers=_facturapi_headers(), timeout=30)
    if not resp.ok:
        raise HTTPException(status_code=502, detail=f"No se pudo verificar la cancelación en Facturapi: HTTP {resp.status_code}")
    return resp.json().get("cancellation_status") or ""


def _facturapi_cancelar_cfdi(invoice_id: str, motivo: str, folio_sustitucion: str = None) -> dict:
    """Cancela un CFDI ya timbrado en Facturapi (DELETE /invoices/{id}) y, si
    el SAT la acepta de inmediato, descarga el acuse (XML+PDF) en el mismo paso."""
    import requests

    params = {"motive": motivo}
    if motivo == "01" and folio_sustitucion:
        params["substitution"] = folio_sustitucion

    try:
        resp = requests.delete(
            f"{_facturapi_base_url()}/invoices/{invoice_id}",
            params=params,
            headers=_facturapi_headers(),
            timeout=30,
        )
        data = resp.json()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Error conectando con Facturapi (cancelación): {e}")
    if not resp.ok:
        detalle = data.get('message') or data
        raise HTTPException(status_code=502, detail=f"Error al cancelar con Facturapi: {detalle}")

    estatus = data.get("cancellation_status") or data.get("status") or ""

    acuse_xml_path = None
    acuse_pdf_path = None
    if estatus == "accepted":
        acuse_xml_path, acuse_pdf_path = _facturapi_descargar_acuse_cancelacion(invoice_id)

    return {"estatus": estatus, "acuse_xml_path": acuse_xml_path, "acuse_pdf_path": acuse_pdf_path}


def _facturapi_construir_y_timbrar_cfdi(nombre_cliente, rfc_cliente, uso_cfdi, metodo_pago, forma_pago,
                                         productos, serie="A", folio=None,
                                         domicilio_fiscal_receptor=None, regimen_fiscal_receptor=None):
    """Camino directo sin preview: crea el borrador y lo timbra en la misma
    llamada. Lo sigue usando /api/facturar y facturas-pago cuando no se
    generó una prefactura de antemano con /generar-prefactura."""
    borrador = _facturapi_crear_borrador(
        nombre_cliente, rfc_cliente, uso_cfdi, metodo_pago, forma_pago,
        productos, serie, folio, domicilio_fiscal_receptor, regimen_fiscal_receptor
    )
    if not borrador["is_ready_to_stamp"]:
        raise HTTPException(
            status_code=400,
            detail=f"El borrador se creó en Facturapi (id={borrador['draft_id']}) pero le faltan datos para timbrar. Revísalo en su dashboard."
        )
    return _facturapi_timbrar_borrador(borrador["draft_id"])


# Switch de proveedor — PAC_PROVIDER=sw (default) | fiscalapi | facturapi
def _construir_y_timbrar_cfdi(*args, **kwargs):
    proveedor = os.getenv("PAC_PROVIDER", "sw").strip().lower()
    if proveedor == "fiscalapi":
        return _fiscalapi_construir_y_timbrar_cfdi(*args, **kwargs)
    if proveedor == "facturapi":
        return _facturapi_construir_y_timbrar_cfdi(*args, **kwargs)
    return _sw_construir_y_timbrar_cfdi(*args, **kwargs)


@app.post("/api/facturar")
def facturar(data: FacturaRequest):
    resultado = _construir_y_timbrar_cfdi(
        nombre_cliente=data.nombre_cliente,
        rfc_cliente=data.rfc_cliente,
        uso_cfdi=data.uso_cfdi,
        metodo_pago=data.metodo_pago,
        forma_pago=data.forma_pago,
        productos=data.productos,
        serie=data.serie,
        folio=data.folio,
        domicilio_fiscal_receptor=data.domicilio_fiscal_receptor,
        regimen_fiscal_receptor=data.regimen_fiscal_receptor,
    )
    return {
        "uuid": resultado["uuid"],
        "cfdi_xml": resultado["xml_bytes"].decode("utf-8"),
        "cfdi_pdf": base64.b64encode(resultado["pdf_bytes"]).decode("utf-8"),
        "xml_url": build_public_url(resultado["xml_path"]),
        "pdf_url": build_public_url(resultado["pdf_path"])
    }


# MODELO IMEI
class IMEI(BaseModel):
    name: str
    description: str
    imei: str
    registeredBy: str
    date: str
    status: str
    technician: str | None = None
    gpsModel: str | None = None

@app.get("/ok")
def get_ok():
    return {"status": "Ok"}


@app.get("/google5bd3c87fea64a137.html", response_class=PlainTextResponse)
def google_verification():
    return "google-site-verification: google5bd3c87fea64a137.html"


@app.get("/imeis")
def get_imeis(articulo_nombre: str = None):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    if articulo_nombre:
        cursor.execute("SELECT * FROM imeis WHERE articulo_nombre=%s", (articulo_nombre,))
    else:
        cursor.execute("SELECT * FROM imeis")
    items = cursor.fetchall()
    cursor.close()
    db.close()
    return items

@app.get("/imeis-vendidos")
def get_imeis_vendidos(articulo_nombre: str = None):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    if articulo_nombre:
        cursor.execute("SELECT * FROM imeis WHERE articulo_nombre=%s", (articulo_nombre,))
    else:
        cursor.execute("SELECT * FROM imeis")
    items = cursor.fetchall()
    cursor.close()
    db.close()
    return items

@app.post("/imeis")
def add_imei(item: IMEI):
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute(
        "INSERT INTO imeis (name, description, imei, registeredBy, date, status, technician, gpsModel) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (item.name, item.description, item.imei, item.registeredBy, item.date, item.status, item.technician, item.gpsModel)
    )
    db.commit()
    cursor.close()
    db.close()
    return {"message": "IMEI registrado exitosamente"}

@app.put("/imeis/{imei_value}")
def update_imei(imei_value: str, imei: dict, current=Depends(require_inventario)):
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute(
        "UPDATE imeis SET name=%s, description=%s, registeredBy=%s, date=%s, status=%s, technician=%s, gpsModel=%s WHERE imei=%s",
        (
            imei.get("name"),
            imei.get("description"),
            imei.get("registeredBy"),
            imei.get("date"),
            imei.get("status"),
            imei.get("technician"),
            imei.get("gpsModel"),
            imei_value
        )
    )
    db.commit()
    cursor.close()
    db.close()
    return {"message": "IMEI actualizado"}





class MovimientoDinero(BaseModel):
    fecha: str
    tipo: str  # 'Ingreso' o 'Egreso'
    concepto: str
    monto: float
    referencia: str = ""
    banco: Optional[str] = None

@app.get("/movimientos-dinero")
def get_movimientos_dinero(request: Request = None):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT * FROM movimientos_dinero ORDER BY fecha DESC")
    movimientos = cursor.fetchall()
    for m in movimientos:
        m["comprobante_url"] = build_public_url(m.get("comprobante_path"), request)
    cursor.close()
    db.close()
    return movimientos

@app.post("/movimientos-dinero")
def add_movimiento_dinero(
    fecha: str = Form(...),
    tipo: str = Form(...),
    concepto: str = Form(...),
    monto: float = Form(...),
    referencia: str = Form(""),
    banco: str = Form(None),
    usuario: str = Form(None),
    archivo: UploadFile = File(None),
    request: Request = None,
):
    import shutil
    db = get_db_connection()
    cursor = db.cursor()
    for _col_sql in (
        "ALTER TABLE movimientos_dinero ADD COLUMN banco VARCHAR(100) NULL",
        "ALTER TABLE movimientos_dinero ADD COLUMN comprobante_path VARCHAR(500) NULL",
        "ALTER TABLE movimientos_dinero ADD COLUMN usuario VARCHAR(150) NULL",
    ):
        try:
            cursor.execute(_col_sql)
            db.commit()
        except Exception:
            pass

    rel_path = None
    if archivo is not None and archivo.filename:
        safe_banco = ''.join(c for c in (banco or '') if c.isalnum() or c in ('-', '_', ' ')).strip() or "SinBanco"
        base_dir = os.path.join("uploads", "movimientos", safe_banco)
        os.makedirs(base_dir, exist_ok=True)
        filename = ''.join(c for c in archivo.filename if c.isalnum() or c in ('-', '_', '.', ' ')).strip() or "comprobante"
        dest_path = os.path.join(base_dir, filename)
        base_name, ext = os.path.splitext(filename)
        counter = 1
        while os.path.exists(dest_path):
            dest_path = os.path.join(base_dir, f"{base_name}_{counter}{ext}")
            counter += 1
        with open(dest_path, "wb") as out:
            shutil.copyfileobj(archivo.file, out)
        rel_path = dest_path.replace("\\", "/")

    cursor.execute(
        "INSERT INTO movimientos_dinero (fecha, tipo, concepto, monto, referencia, banco, usuario, comprobante_path) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (fecha, tipo, concepto, monto, referencia, banco, usuario or None, rel_path)
    )
    db.commit()
    new_id = cursor.lastrowid
    cursor.close()
    db.close()
    return {
        "message": "Movimiento registrado",
        "id": new_id,
        "comprobante_path": rel_path,
        "comprobante_url": build_public_url(rel_path, request),
    }

@app.delete("/movimientos-dinero/{movimiento_id}/comprobante")
def eliminar_comprobante_movimiento_dinero(movimiento_id: int):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT comprobante_path FROM movimientos_dinero WHERE id=%s", (movimiento_id,))
    row = cursor.fetchone()
    if not row:
        cursor.close(); db.close()
        raise HTTPException(status_code=404, detail="Movimiento no encontrado")
    path = row.get("comprobante_path")
    cursor2 = db.cursor()
    cursor2.execute("UPDATE movimientos_dinero SET comprobante_path=NULL WHERE id=%s", (movimiento_id,))
    db.commit()
    cursor2.close(); cursor.close(); db.close()
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except Exception:
            pass
    return {"message": "Comprobante eliminado"}

@app.put("/movimientos-dinero/{movimiento_id}")
def editar_movimiento_dinero(movimiento_id: int, data: dict = Body(...)):
    """Edición desde la tabla unificada de Comprobantes — mismos campos editables
    (banco, nombre/concepto, monto) que notas y facturas."""
    campos_validos = {'fecha', 'tipo', 'concepto', 'monto', 'referencia', 'banco', 'usuario', 'validado', 'orden_manual'}
    campos = []
    valores = []
    for k, v in data.items():
        if k in campos_validos:
            campos.append(f"{k}=%s")
            valores.append(v)
    if not campos:
        raise HTTPException(status_code=400, detail="Nada que actualizar")
    db = get_db_connection()
    cursor = db.cursor()
    for _col_sql in (
        "ALTER TABLE movimientos_dinero ADD COLUMN banco VARCHAR(100) NULL",
        "ALTER TABLE movimientos_dinero ADD COLUMN validado TINYINT(1) NOT NULL DEFAULT 0",
        "ALTER TABLE movimientos_dinero ADD COLUMN usuario VARCHAR(150) NULL",
        "ALTER TABLE movimientos_dinero ADD COLUMN orden_manual INT NULL",
    ):
        try:
            cursor.execute(_col_sql)
            db.commit()
        except Exception:
            pass
    cursor.execute("SELECT id FROM movimientos_dinero WHERE id=%s", (movimiento_id,))
    if not cursor.fetchone():
        cursor.close()
        db.close()
        raise HTTPException(status_code=404, detail="Movimiento no encontrado")
    valores.append(movimiento_id)
    cursor.execute(f"UPDATE movimientos_dinero SET {', '.join(campos)} WHERE id=%s", valores)
    db.commit()
    cursor.close()
    db.close()
    return {"message": "Movimiento actualizado", "id": movimiento_id}

@app.delete("/movimientos-dinero/{movimiento_id}")
def delete_movimiento_dinero(movimiento_id: int):
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute("DELETE FROM movimientos_dinero WHERE id=%s", (movimiento_id,))
    db.commit()
    cursor.close()
    db.close()
    return {"message": "Movimiento de dinero eliminado"}


# MODELO COTIZACION
class Cotizacion(BaseModel):
    id: Optional[int]
    cliente_id: int
    fecha: str
    descripcion: Optional[str] = ""
    monto: float
    status: Optional[str] = "Pendiente"
    usuario_id: Optional[int] = None
    observaciones: Optional[str] = ""
    articulos: Optional[dict] = None
    autorizada: Optional[bool] = False
    fecha_autorizacion: Optional[str] = None
    venta_id: Optional[int] = None
    vendedor: Optional[str] = None         # <-- AGREGAR
    descuento: Optional[float] = 0         # <-- AGREGAR

@app.get("/cotizaciones")
def get_cotizaciones():
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT * FROM cotizaciones")
    cotizaciones = cursor.fetchall()
    cursor.close()
    db.close()
    return cotizaciones

@app.get("/cotizaciones/{cotizacion_id}")
def get_cotizacion(cotizacion_id: int):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT * FROM cotizaciones WHERE id=%s", (cotizacion_id,))
    cotizacion = cursor.fetchone()
    cursor.close()
    db.close()
    if not cotizacion:
        raise HTTPException(status_code=404, detail="Cotización no encontrada")
    return cotizacion

@app.post("/cotizaciones")
def add_cotizacion(cotizacion: Cotizacion):
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute(
        "INSERT INTO cotizaciones (cliente_id, fecha, descripcion, monto, status, usuario_id, observaciones, articulos, autorizada, fecha_autorizacion, venta_id, vendedor, descuento) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            cotizacion.cliente_id,
            cotizacion.fecha,
            cotizacion.descripcion,
            cotizacion.monto,
            cotizacion.status,
            cotizacion.usuario_id,
            cotizacion.observaciones,
            json.dumps(cotizacion.articulos) if cotizacion.articulos else None,
            cotizacion.autorizada,
            cotizacion.fecha_autorizacion,
            cotizacion.venta_id,
            cotizacion.vendedor,           # <-- AGREGAR
            cotizacion.descuento           # <-- AGREGAR
        )
    )
    db.commit()
    cursor.close()
    db.close()
    return {"message": "Cotización registrada exitosamente"}

@app.put("/cotizaciones/{cotizacion_id}")
def update_cotizacion(cotizacion_id: int, cotizacion: Cotizacion):
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute(
        "UPDATE cotizaciones SET cliente_id=%s, fecha=%s, descripcion=%s, monto=%s, status=%s, usuario_id=%s, observaciones=%s, articulos=%s, autorizada=%s, fecha_autorizacion=%s, venta_id=%s, vendedor=%s, descuento=%s WHERE id=%s",
        (
            cotizacion.cliente_id,
            cotizacion.fecha,
            cotizacion.descripcion,
            cotizacion.monto,
            cotizacion.status,
            cotizacion.usuario_id,
            cotizacion.observaciones,
            json.dumps(cotizacion.articulos) if cotizacion.articulos else None,
            cotizacion.autorizada,
            cotizacion.fecha_autorizacion,
            cotizacion.venta_id,
            cotizacion.vendedor,           # <-- AGREGAR
            cotizacion.descuento,          # <-- AGREGAR
            cotizacion_id
        )
    )
    db.commit()
    cursor.close()
    db.close()
    return {"message": "Cotización actualizada exitosamente"}

@app.delete("/cotizaciones/{cotizacion_id}")
def delete_cotizacion(cotizacion_id: int):
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute("DELETE FROM cotizaciones WHERE id=%s", (cotizacion_id,))
    db.commit()
    cursor.close()
    db.close()
    return {"message": "Cotización eliminada"}

# MODELO EVENTO (imei eliminado)
class Evento(BaseModel):
    title: str
    descripcion: str
    cliente: str
    technician: str
    start: str
    status: str

@app.get("/eventos")
def get_eventos():
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT * FROM eventos")
    eventos = cursor.fetchall()
    cursor.close()
    db.close()
    return eventos

@app.patch("/eventos/{evento_id}")
def update_evento_status(evento_id: int, data: dict):
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute(
        "UPDATE eventos SET status=%s WHERE id=%s",
        (data.get("status"), evento_id)
    )
    db.commit()
    cursor.close()
    db.close()
    return {"message": "Estado del evento actualizado"}

@app.post("/eventos")
def add_evento(evento: Evento):
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute(
        "INSERT INTO eventos (title, descripcion, cliente, technician, start, status) VALUES (%s, %s, %s, %s, %s, %s)",
        (evento.title, evento.descripcion, evento.cliente, evento.technician, evento.start, evento.status)
    )
    db.commit()
    cursor.close()
    return {"message": "Evento creado exitosamente"}

class Reporte(BaseModel):
    eventoId: Optional[int] = None
    imei: Optional[str] = None
    cotizacion: str
    technician: Optional[str] = None
    start: str
    status: str
    modelo: str
    placa: str
    cliente: str
    observaciones: str
    medio_pago: Optional[str] = None
    pagado: Optional[bool] = False

@app.post("/reportes")
def add_reporte(reporte: Reporte):
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute(
        "INSERT INTO reportes (eventoId, imei, cotizacion, technician, start, status, modelo, placa, cliente, observaciones, medio_pago, pagado) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            reporte.eventoId,
            reporte.imei,
            reporte.cotizacion,
            reporte.technician,
            reporte.start,
            reporte.status,
            reporte.modelo,
            reporte.placa,
            reporte.cliente,
            reporte.observaciones,
            reporte.medio_pago,
            int(reporte.pagado) if reporte.pagado is not None else 0

        )
    )
    db.commit()
    cursor.close()
    return {"message": "Reporte creado exitosamente"}

@app.get("/reportes")
def get_reportes(eventoId: int = Query(...)):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT * FROM reportes WHERE eventoId = %s", (eventoId,))
    reportes = cursor.fetchall()
    cursor.close()
    db.close()
    return reportes

# MODELO USUARIO
class Usuario(BaseModel):
    username: str
    password: str
    perfil: str

@app.on_event("startup")
def migracion_usuarios_ultimo_ping():
    """ultima_sesion = ultimo login real (solo /token). ultimo_ping = latido
    de app abierta (heartbeat desde el dashboard). 'Conectado' = ultimo_ping
    dentro de los ultimos ~3 min.

    usuarios_login_log: bitacora append-only de cada autenticacion con
    contrasena (una fila por POST /token exitoso, con IP y user-agent). Es el
    registro incuestionable de 'cuando ingreso realmente' — no depende de una
    sesion recordada ni de la palabra de nadie."""
    db = get_db_connection()
    cursor = db.cursor()
    try:
        cursor.execute("ALTER TABLE usuarios ADD COLUMN ultimo_ping DATETIME NULL")
    except Exception:
        pass
    try:
        cursor.execute("ALTER TABLE usuarios ADD COLUMN ultima_pagina VARCHAR(100) NULL")
    except Exception:
        pass
    try:
        cursor.execute("ALTER TABLE usuarios ADD COLUMN session_version INT NOT NULL DEFAULT 1")
    except Exception:
        pass
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS usuarios_login_log (
            id INT AUTO_INCREMENT PRIMARY KEY,
            user_id INT NOT NULL,
            username VARCHAR(150) NULL,
            ts DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            ip VARCHAR(45) NULL,
            user_agent VARCHAR(255) NULL,
            INDEX ix_login_log_user (user_id, ts)
        )
    """)
    db.commit()
    cursor.close()
    db.close()


@app.get("/usuarios")
def get_usuarios():
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("""
        SELECT
            ROW_NUMBER() OVER (ORDER BY id) AS consecutivo,
            id,
            username,
            perfil,
            ultima_sesion,
            ultimo_ping,
            ultima_pagina
        FROM usuarios
    """)
    usuarios = cursor.fetchall()
    cursor.close()
    db.close()
    return usuarios

@app.post("/usuarios")
def add_usuario(usuario: Usuario, current=Depends(require_admin)):
    from passlib.context import CryptContext
    pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
    hashed_password = pwd_context.hash(usuario.password)
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute(
        "INSERT INTO usuarios (username, password, perfil) VALUES (%s, %s, %s)",
        (usuario.username, hashed_password, usuario.perfil)
    )
    db.commit()
    cursor.close()
    db.close()
    return {"message": "Usuario registrado exitosamente"}

class LoginRequest(BaseModel):
    username: str
    password: str

class RegistrarSesionRequest(BaseModel):
    pagina: str | None = None

@app.post("/usuarios/{usuario_id}/impersonar")
def impersonar_usuario(usuario_id: int, current=Depends(require_admin)):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT id, username, perfil, session_version FROM usuarios WHERE id=%s", (usuario_id,))
    user = cursor.fetchone()
    cursor.close()
    db.close()
    if not user:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")
    access_token = create_access_token(data={"sub": user["username"], "user_id": user["id"], "sv": user.get("session_version", 1)})
    return {
        "access_token": access_token,
        "token_type": "bearer",
        "user": {"id": user["id"], "username": user["username"], "perfil": user["perfil"]},
    }

@app.post("/usuarios/{usuario_id}/forzar-logout")
def forzar_logout(usuario_id: int, current=Depends(require_admin)):
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute("UPDATE usuarios SET session_version = session_version + 1 WHERE id = %s", (usuario_id,))
    db.commit()
    cursor.close()
    db.close()
    return {"success": True}

@app.post("/usuarios/registrar-sesion")
def registrar_sesion(body: RegistrarSesionRequest = RegistrarSesionRequest(), current=Depends(get_current_user)):
    # Heartbeat: marca al usuario como conectado ahora. El user_id sale del
    # token (no del body) — así el "conectado" no se puede falsear a nombre de
    # otro. NO toca ultima_sesion (eso es solo el login real en /token).
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute(
        "UPDATE usuarios SET ultimo_ping = NOW(), ultima_pagina = %s WHERE id = %s",
        (body.pagina, current["user_id"])
    )
    db.commit()
    cursor.close()
    db.close()
    return {"success": True}


@app.get("/usuarios/{usuario_id}/logins")
def get_logins_usuario(usuario_id: int, limit: int = Query(30, ge=1, le=200),
                       current=Depends(get_current_user)):
    """Historial de autenticaciones reales (POST /token) del usuario. Fuente
    de verdad de 'cuándo ingresó', con IP y equipo."""
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute(
        "SELECT id, ts, ip, user_agent FROM usuarios_login_log "
        "WHERE user_id=%s ORDER BY ts DESC LIMIT %s",
        (usuario_id, limit),
    )
    rows = cursor.fetchall()
    cursor.close()
    db.close()
    for r in rows:
        if r.get("ts") and hasattr(r["ts"], "isoformat"):
            r["ts"] = r["ts"].isoformat()
    return rows

# MODELO ARTICULO
class Articulo(BaseModel):
    id: Optional[int]
    codigo: str
    nombre: str
    pagina: str
    tipo: Optional[str]
    sku: Optional[str]
    unidad: Optional[str]
    precioVenta: Optional[float]
    impuesto: Optional[str]   # <-- AGREGA ESTA LÍNEA
    descripcion: Optional[str]
    stock: Optional[int]
    ubicacion_id: Optional[int]
    precioCompra: Optional[float]
    codigoSat: Optional[str]
    unidadSat: Optional[str]
    codigoUnidadSat: Optional[str]
    codigo: Optional[str] = ""
    pagina: Optional[str] = ""

@app.get("/articulos")
def get_articulos():
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT * FROM articulos WHERE stock > 0")
    articulos = cursor.fetchall()
    cursor.close()
    db.close()
    return articulos

@app.post("/articulos")
def add_articulo(articulo: Articulo):
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute(
        "INSERT INTO articulos (codigo, nombre, pagina, tipo, sku, unidad, precioVenta, impuesto, descripcion, precioCompra, codigoSat, unidadSat, codigoUnidadSat) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            articulo.codigo,
            articulo.nombre,
            articulo.pagina,
            articulo.tipo,
            articulo.sku,
            articulo.unidad,
            articulo.precioVenta,
            articulo.impuesto,
            articulo.descripcion,
            articulo.precioCompra,
            articulo.codigoSat,
            articulo.unidadSat,
            articulo.codigoUnidadSat
        )
    )
    db.commit()
    cursor.close()
    db.close()
    return {"message": "Artículo registrado exitosamente"}

@app.put("/articulos/{articulo_id}")
def update_articulo(articulo_id: int, articulo: dict):
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute(
        "UPDATE articulos SET codigo=%s, nombre=%s, pagina=%s, tipo=%s, sku=%s, unidad=%s, precioVenta=%s, impuesto=%s, descripcion=%s, precioCompra=%s, codigoSat=%s, unidadSat=%s, codigoUnidadSat=%s WHERE id=%s",
        (
            articulo.get("codigo"),
            articulo.get("nombre"),
            articulo.get("pagina"),
            articulo.get("tipo"),
            articulo.get("sku"),
            articulo.get("unidad"),
            articulo.get("precioVenta"),
            articulo.get("impuesto"),
            articulo.get("descripcion"),
            articulo.get("precioCompra"),
            articulo.get("codigoSat"),
            articulo.get("unidadSat"),
            articulo.get("codigoUnidadSat"),
            articulo_id
        )
    )
    db.commit()
    cursor.close()
    db.close()
    return {"message": "Artículo actualizado"}

@app.delete("/articulos/{articulo_id}")
def delete_articulo(articulo_id: int):
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute("DELETE FROM articulos WHERE id=%s", (articulo_id,))
    db.commit()
    cursor.close()
    db.close()
    return {"message": "Artículo eliminado"}

@app.get("/articulos/{articulo_id}/stock")
def get_stock_articulo(articulo_id: int):
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute("SELECT COUNT(*) FROM imeis WHERE articulo_id=%s", (articulo_id,))
    stock = cursor.fetchone()[0]
    cursor.close()
    db.close()
    return {"stock": stock}

@app.post("/articulos/{articulo_id}/asignar-imeis")
def asignar_imeis_a_articulo(articulo_id: int, imeis: list[str]):
    db = get_db_connection()
    cursor = db.cursor()
    for imei in imeis:
        cursor.execute("UPDATE imeis SET articulo_id=%s WHERE imei=%s", (articulo_id, imei))
    db.commit()
    cursor.close()
    db.close()
    return {"message": "IMEIs asignados"}

from pydantic import BaseModel

class RegistrarAsignarIMEIsRequest(BaseModel):
    imeis: list[str]
    registeredBy: str = "Sistema"

@app.post("/articulos/{articulo_id}/registrar-y-asignar-imeis")
def registrar_y_asignar_imeis(articulo_id: int, data: RegistrarAsignarIMEIsRequest):
    db = get_db_connection()
    cursor = db.cursor()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for imei in data.imeis:
        cursor.execute("UPDATE imeis SET articulo_id=%s WHERE imei=%s", (articulo_id, imei))
        if cursor.rowcount == 0:
            cursor.execute(
                "INSERT INTO imeis (name, description, imei, registeredBy, date, status, articulo_id) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                ("IMEI", data.registeredBy, imei, data.registeredBy, now, "Disponible", articulo_id)
            )
    db.commit()
    cursor.close()
    db.close()
    return {"message": "IMEIs registrados y asignados"}

class RegistrarAsignarIMEIsNombreRequest(BaseModel):
    imeis: list[str]
    registeredBy: str = "Sistema"

@app.post("/articulos/nombre/{articulo_nombre}/registrar-y-asignar-imeis")
def registrar_y_asignar_imeis_nombre(articulo_nombre: str, data: RegistrarAsignarIMEIsNombreRequest):
    db = get_db_connection()
    cursor = db.cursor()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for imei in data.imeis:
        cursor.execute("UPDATE imeis SET articulo_nombre=%s WHERE imei=%s", (articulo_nombre, imei))
        if cursor.rowcount == 0:
            cursor.execute(
                "INSERT INTO imeis (name, description, imei, registeredBy, date, status, articulo_nombre) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                ("IMEI", data.registeredBy, imei, data.registeredBy, now, "Disponible", articulo_nombre)
            )
    db.commit()
    cursor.close()
    db.close()
    return {"message": "IMEIs registrados y asignados"}

@app.get("/articulos/nombre/{articulo_nombre}/stock")
def get_stock_articulo_nombre(articulo_nombre: str):
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute("SELECT COUNT(*) FROM imeis WHERE articulo_nombre=%s", (articulo_nombre,))
    stock = cursor.fetchone()[0]
    cursor.close()
    db.close()
    return {"stock": stock}

# MODELO CLIENTE
class Cliente(BaseModel):
    nombre: str
    correo: Optional[str] = ""
    direccion: Optional[str] = ""
    telefonos: Optional[list[str]] = []
    usuarios: Optional[list[str]] = []
    plataformas: Optional[list[str]] = []
    atendidoPor: Optional[str] = ""
    usuarioSesion: Optional[str] = ""
    rfc: Optional[str] = None
    constancia_path: Optional[str] = None
    calle_numero: Optional[str] = None
    colonia: Optional[str] = None
    codigo_postal: Optional[str] = None
    regimen_fiscal: Optional[str] = None

@app.get("/clientes")
def get_clientes():
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT * FROM clientes")
    clientes = cursor.fetchall()
    for cliente in clientes:
        # Obtener teléfonos
        cursor.execute("SELECT telefono FROM telefonos_cliente WHERE cliente_id=%s", (cliente["id"],))
        cliente["telefonos"] = [t["telefono"] for t in cursor.fetchall()]
        # Obtener usuarios
        cursor.execute("SELECT usuario FROM usuarios_cliente WHERE cliente_id=%s", (cliente["id"],))
        cliente["usuarios"] = [u["usuario"] for u in cursor.fetchall()]
        # Obtener plataformas
        cursor.execute("SELECT plataforma FROM plataformas_cliente WHERE cliente_id=%s", (cliente["id"],))
        cliente["plataformas"] = [p["plataforma"] for p in cursor.fetchall()]
        # Build public URL for constancia
        if cliente.get("constancia_path"):
            cliente["constancia_path"] = build_public_url(cliente["constancia_path"])
    cursor.close()
    db.close()
    return clientes

@app.post("/clientes")
def add_cliente(cliente: Cliente):
    _validar_correo_cliente(cliente.correo)
    db = get_db_connection()
    cursor = db.cursor()
    try:
        cursor.execute("ALTER TABLE clientes ADD COLUMN atendidoPor VARCHAR(255) NULL")
    except Exception:
        pass
    try:
        cursor.execute("ALTER TABLE clientes ADD COLUMN usuarioSesion VARCHAR(255) NULL")
    except Exception:
        pass
    try:
        cursor.execute("ALTER TABLE clientes ADD COLUMN rfc VARCHAR(20) NULL")
    except Exception:
        pass
    try:
        cursor.execute("ALTER TABLE clientes ADD COLUMN constancia_path VARCHAR(255) NULL")
    except Exception:
        pass
    try:
        cursor.execute("ALTER TABLE clientes ADD COLUMN calle_numero VARCHAR(255) NULL")
    except Exception:
        pass
    try:
        cursor.execute("ALTER TABLE clientes ADD COLUMN colonia VARCHAR(255) NULL")
    except Exception:
        pass
    try:
        cursor.execute("ALTER TABLE clientes ADD COLUMN codigo_postal VARCHAR(5) NULL")
    except Exception:
        pass
    try:
        cursor.execute("ALTER TABLE clientes ADD COLUMN regimen_fiscal VARCHAR(3) NULL")
    except Exception:
        pass
    try:
        cursor.execute("ALTER TABLE clientes ADD COLUMN facturapi_customer_id VARCHAR(50) NULL")
    except Exception:
        pass
    cursor.execute(
        """INSERT INTO clientes
           (nombre, correo, direccion, atendidoPor, usuarioSesion, rfc, constancia_path,
            calle_numero, colonia, codigo_postal, regimen_fiscal)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
        (cliente.nombre, cliente.correo, cliente.direccion, cliente.atendidoPor, cliente.usuarioSesion, cliente.rfc, cliente.constancia_path,
         cliente.calle_numero, cliente.colonia, cliente.codigo_postal, cliente.regimen_fiscal)
    )
    cliente_id = cursor.lastrowid
    for tel in cliente.telefonos or []:
        cursor.execute("INSERT INTO telefonos_cliente (cliente_id, telefono) VALUES (%s, %s)", (cliente_id, tel))
    for usuario in cliente.usuarios or []:
        cursor.execute("INSERT INTO usuarios_cliente (cliente_id, usuario) VALUES (%s, %s)", (cliente_id, usuario))
    for plataforma in cliente.plataformas or []:
        cursor.execute("INSERT INTO plataformas_cliente (cliente_id, plataforma) VALUES (%s, %s)", (cliente_id, plataforma))
    db.commit()
    cursor.close()
    db.close()

    # Alta best-effort en Facturapi — si falla, el cliente ya quedó guardado
    # en nuestro CRM de todos modos; se puede sincronizar después a mano
    # desde /clientes/{id}/facturapi/sincronizar.
    facturapi_customer_id = None
    if os.getenv("PAC_PROVIDER", "sw").strip().lower() == "facturapi" and cliente.nombre:
        try:
            fp_data = _facturapi_crear_cliente(_facturapi_mapear_cliente(
                nombre=cliente.nombre, rfc=cliente.rfc, regimen_fiscal=cliente.regimen_fiscal,
                codigo_postal=cliente.codigo_postal, correo=cliente.correo,
            ))
            facturapi_customer_id = fp_data.get("id")
            if facturapi_customer_id:
                db2 = _get_db(); cur2 = db2.cursor()
                cur2.execute("UPDATE clientes SET facturapi_customer_id=%s WHERE id=%s", (facturapi_customer_id, cliente_id))
                db2.commit(); cur2.close(); db2.close()
        except Exception:
            pass

    return {"message": "Cliente registrado exitosamente", "id": cliente_id, "facturapi_customer_id": facturapi_customer_id}


class ClienteFindOrCreateRequest(BaseModel):
    nombre: str
    usuario: Optional[str] = None
    telefono: Optional[str] = None
    plataforma: Optional[str] = None  # ya mapeado a lo que usa la tabla (ej. "Wanway"/"Tracksolidpro")


@app.post("/clientes/find-or-create")
def find_or_create_cliente(data: ClienteFindOrCreateRequest):
    """Usado por el bot de WhatsApp: cuando crea un reporte ya consultó al
    cliente en IOP/Tracksolid (nombre real, usuario/login, teléfono) — en vez
    de descartar ese dato, lo aprovecha para tener/actualizar el cliente en
    el CRM sin que nadie tenga que darlo de alta a mano después.
    Busca primero por usuario, luego por teléfono; si existe, solo rellena lo
    que le falte (no pisa nombre/correo/etc. ya capturados a mano). Si no
    existe, crea un cliente nuevo con lo que se tenga (correo/dirección
    quedan vacíos — eso el bot no lo sabe)."""
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)

    cliente_id = None
    if data.usuario:
        cursor.execute("SELECT cliente_id FROM usuarios_cliente WHERE LOWER(usuario)=LOWER(%s) LIMIT 1", (data.usuario,))
        row = cursor.fetchone()
        if row:
            cliente_id = row["cliente_id"]
    if not cliente_id and data.telefono:
        cursor.execute("SELECT cliente_id FROM telefonos_cliente WHERE telefono=%s LIMIT 1", (data.telefono,))
        row = cursor.fetchone()
        if row:
            cliente_id = row["cliente_id"]

    cursor2 = db.cursor()
    if cliente_id:
        if data.usuario:
            cursor.execute("SELECT 1 FROM usuarios_cliente WHERE cliente_id=%s AND LOWER(usuario)=LOWER(%s)", (cliente_id, data.usuario))
            if not cursor.fetchone():
                cursor2.execute("INSERT INTO usuarios_cliente (cliente_id, usuario) VALUES (%s, %s)", (cliente_id, data.usuario))
        if data.telefono:
            cursor.execute("SELECT 1 FROM telefonos_cliente WHERE cliente_id=%s AND telefono=%s", (cliente_id, data.telefono))
            if not cursor.fetchone():
                cursor2.execute("INSERT INTO telefonos_cliente (cliente_id, telefono) VALUES (%s, %s)", (cliente_id, data.telefono))
        if data.plataforma:
            cursor.execute("SELECT 1 FROM plataformas_cliente WHERE cliente_id=%s AND plataforma=%s", (cliente_id, data.plataforma))
            if not cursor.fetchone():
                cursor2.execute("INSERT INTO plataformas_cliente (cliente_id, plataforma) VALUES (%s, %s)", (cliente_id, data.plataforma))
        db.commit()
        cursor2.close(); cursor.close(); db.close()
        return {"cliente_id": cliente_id, "creado": False}

    cursor.close()
    cursor2.execute("INSERT INTO clientes (nombre, correo, direccion) VALUES (%s, %s, %s)", (data.nombre, "", ""))
    nuevo_id = cursor2.lastrowid
    if data.usuario:
        cursor2.execute("INSERT INTO usuarios_cliente (cliente_id, usuario) VALUES (%s, %s)", (nuevo_id, data.usuario))
    if data.telefono:
        cursor2.execute("INSERT INTO telefonos_cliente (cliente_id, telefono) VALUES (%s, %s)", (nuevo_id, data.telefono))
    if data.plataforma:
        cursor2.execute("INSERT INTO plataformas_cliente (cliente_id, plataforma) VALUES (%s, %s)", (nuevo_id, data.plataforma))
    db.commit()
    cursor2.close(); db.close()
    return {"cliente_id": nuevo_id, "creado": True}


@app.put("/clientes/{cliente_id}")
def update_cliente(cliente_id: int, cliente: Cliente):
    _validar_correo_cliente(cliente.correo)
    db = get_db_connection()
    cursor = db.cursor()
    try:
        cursor.execute("ALTER TABLE clientes ADD COLUMN atendidoPor VARCHAR(255) NULL")
    except Exception:
        pass
    try:
        cursor.execute("ALTER TABLE clientes ADD COLUMN usuarioSesion VARCHAR(255) NULL")
    except Exception:
        pass
    try:
        cursor.execute("ALTER TABLE clientes ADD COLUMN rfc VARCHAR(20) NULL")
    except Exception:
        pass
    try:
        cursor.execute("ALTER TABLE clientes ADD COLUMN constancia_path VARCHAR(255) NULL")
    except Exception:
        pass
    try:
        cursor.execute("ALTER TABLE clientes ADD COLUMN calle_numero VARCHAR(255) NULL")
    except Exception:
        pass
    try:
        cursor.execute("ALTER TABLE clientes ADD COLUMN colonia VARCHAR(255) NULL")
    except Exception:
        pass
    try:
        cursor.execute("ALTER TABLE clientes ADD COLUMN codigo_postal VARCHAR(5) NULL")
    except Exception:
        pass
    try:
        cursor.execute("ALTER TABLE clientes ADD COLUMN regimen_fiscal VARCHAR(3) NULL")
    except Exception:
        pass
    try:
        cursor.execute("ALTER TABLE clientes ADD COLUMN facturapi_customer_id VARCHAR(50) NULL")
    except Exception:
        pass
    cursor.execute(
        """UPDATE clientes
           SET nombre=%s, correo=%s, direccion=%s, atendidoPor=%s, usuarioSesion=%s, rfc=%s, constancia_path=%s,
               calle_numero=%s, colonia=%s, codigo_postal=%s, regimen_fiscal=%s
           WHERE id=%s""",
        (cliente.nombre, cliente.correo, cliente.direccion, cliente.atendidoPor, cliente.usuarioSesion, cliente.rfc, cliente.constancia_path,
         cliente.calle_numero, cliente.colonia, cliente.codigo_postal, cliente.regimen_fiscal, cliente_id)
    )
    cursor.execute("DELETE FROM telefonos_cliente WHERE cliente_id=%s", (cliente_id,))
    for tel in cliente.telefonos or []:
        cursor.execute("INSERT INTO telefonos_cliente (cliente_id, telefono) VALUES (%s, %s)", (cliente_id, tel))
    cursor.execute("DELETE FROM usuarios_cliente WHERE cliente_id=%s", (cliente_id,))
    for usuario in cliente.usuarios or []:
        cursor.execute("INSERT INTO usuarios_cliente (cliente_id, usuario) VALUES (%s, %s)", (cliente_id, usuario))
    cursor.execute("DELETE FROM plataformas_cliente WHERE cliente_id=%s", (cliente_id,))
    for plataforma in cliente.plataformas or []:
        cursor.execute("INSERT INTO plataformas_cliente (cliente_id, plataforma) VALUES (%s, %s)", (cliente_id, plataforma))

    cursor.execute("SELECT facturapi_customer_id FROM clientes WHERE id=%s", (cliente_id,))
    row = cursor.fetchone()
    facturapi_customer_id = row[0] if row else None

    db.commit()
    cursor.close()
    db.close()

    # Igual que en la creación: mantiene sincronizado el cliente en Facturapi
    # con lo que se acaba de editar aquí — best-effort, nunca tumba la edición.
    if os.getenv("PAC_PROVIDER", "sw").strip().lower() == "facturapi" and cliente.nombre:
        campos = _facturapi_mapear_cliente(
            nombre=cliente.nombre, rfc=cliente.rfc, regimen_fiscal=cliente.regimen_fiscal,
            codigo_postal=cliente.codigo_postal, correo=cliente.correo,
        )
        try:
            if facturapi_customer_id:
                _facturapi_actualizar_cliente(facturapi_customer_id, campos)
            else:
                fp_data = _facturapi_crear_cliente(campos)
                nuevo_id = fp_data.get("id")
                if nuevo_id:
                    db2 = _get_db(); cur2 = db2.cursor()
                    cur2.execute("UPDATE clientes SET facturapi_customer_id=%s WHERE id=%s", (nuevo_id, cliente_id))
                    db2.commit(); cur2.close(); db2.close()
        except Exception:
            pass

    return {"message": "Cliente actualizado"}

@app.delete("/clientes/{cliente_id}")
def delete_cliente(cliente_id: int):
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute("DELETE FROM clientes WHERE id=%s", (cliente_id,))
    db.commit()
    cursor.close()
    db.close()
    return {"message": "Cliente eliminado"}


@app.post("/clientes/{cliente_id}/facturapi/sincronizar")
def sincronizar_cliente_facturapi(cliente_id: int):
    """Da de alta (o actualiza si ya existe) al cliente en Facturapi con lo
    que tengamos capturado en nuestro CRM. Cubre clientes creados antes de
    que esta sincronización existiera, o donde el alta automática falló."""
    proveedor = os.getenv("PAC_PROVIDER", "sw").strip().lower()
    if proveedor != "facturapi":
        raise HTTPException(status_code=400, detail="Esta función solo aplica con PAC_PROVIDER=facturapi")

    db = _get_db()
    cursor = db.cursor(dictionary=True)
    try:
        cursor.execute("ALTER TABLE clientes ADD COLUMN facturapi_customer_id VARCHAR(50) NULL")
    except Exception:
        pass
    cursor.execute(
        "SELECT id, nombre, correo, rfc, codigo_postal, regimen_fiscal, facturapi_customer_id FROM clientes WHERE id=%s",
        (cliente_id,)
    )
    cliente = cursor.fetchone()
    if not cliente:
        cursor.close(); db.close()
        raise HTTPException(status_code=404, detail="Cliente no encontrado")
    if not cliente.get("nombre"):
        cursor.close(); db.close()
        raise HTTPException(status_code=400, detail="El cliente no tiene nombre — no se puede sincronizar")
    cursor.close(); db.close()

    campos = _facturapi_mapear_cliente(
        nombre=cliente["nombre"], rfc=cliente.get("rfc"), regimen_fiscal=cliente.get("regimen_fiscal"),
        codigo_postal=cliente.get("codigo_postal"), correo=cliente.get("correo"),
    )

    if cliente.get("facturapi_customer_id"):
        fp_data = _facturapi_actualizar_cliente(cliente["facturapi_customer_id"], campos)
        facturapi_id = cliente["facturapi_customer_id"]
    else:
        fp_data = _facturapi_crear_cliente(campos)
        facturapi_id = fp_data.get("id")
        db2 = _get_db(); cur2 = db2.cursor()
        cur2.execute("UPDATE clientes SET facturapi_customer_id=%s WHERE id=%s", (facturapi_id, cliente_id))
        db2.commit(); cur2.close(); db2.close()

    return {"message": "Sincronizado con Facturapi", "facturapi_customer_id": facturapi_id, "facturapi": fp_data}


@app.post("/clientes/{cliente_id}/facturapi/enviar-liga")
def enviar_liga_captura_fiscal(cliente_id: int):
    """Le manda al cliente, por correo vía Facturapi, la liga hospedada por
    ellos para que capture/corrija sus propios datos fiscales — evita que
    nosotros tengamos que adivinar RFC/domicilio/régimen. Sincroniza primero
    si todavía no existe en Facturapi."""
    sync = sincronizar_cliente_facturapi(cliente_id)
    facturapi_id = sync["facturapi_customer_id"]
    if not facturapi_id:
        raise HTTPException(status_code=502, detail="No se pudo obtener el id de Facturapi del cliente")
    resultado = _facturapi_enviar_liga_edicion(facturapi_id)
    return {"message": "Liga de captura fiscal enviada", "facturapi": resultado}


@app.get("/clientes/{cliente_id}/facturapi/validar-fiscal")
def validar_fiscal_cliente_facturapi(cliente_id: int):
    """Checa contra el SAT (vía Facturapi) si el RFC/régimen/domicilio que
    tiene guardados el cliente en Facturapi son válidos. Igual que
    enviar-liga, sincroniza primero si el cliente todavía no existe en
    Facturapi — no tiene caso mandar al usuario a buscar un botón de
    'sincronizar' que no existe en la UI.

    Además persiste el resultado (facturapi_validado/facturapi_validado_fecha)
    para que el datatable de Clientes muestre un indicador sin tener que
    volver a preguntarle a Facturapi, y jala de vuelta el RFC/régimen/CP
    reales que el cliente haya capturado por su cuenta vía la liga de
    auto-captura — si no se hace esto el CRM se queda para siempre con el
    RFC genérico placeholder que se manda al dar de alta."""
    sync = sincronizar_cliente_facturapi(cliente_id)
    facturapi_id = sync["facturapi_customer_id"]
    if not facturapi_id:
        raise HTTPException(status_code=502, detail="No se pudo obtener el id de Facturapi del cliente")
    resultado = _facturapi_validar_info_fiscal(facturapi_id)
    es_valido = bool(resultado.get("is_valid", resultado.get("valid")))

    db = _get_db()
    cursor = db.cursor()
    for _col_sql in (
        "ALTER TABLE clientes ADD COLUMN facturapi_validado TINYINT(1) NOT NULL DEFAULT 0",
        "ALTER TABLE clientes ADD COLUMN facturapi_validado_fecha DATETIME NULL",
    ):
        try:
            cursor.execute(_col_sql)
        except Exception:
            pass

    try:
        cliente_facturapi = _facturapi_obtener_cliente(facturapi_id)
    except Exception:
        cliente_facturapi = None

    if cliente_facturapi and cliente_facturapi.get("tax_id") and cliente_facturapi["tax_id"] != RFC_PUBLICO_GENERAL:
        zip_code = (cliente_facturapi.get("address") or {}).get("zip")
        cursor.execute(
            "UPDATE clientes SET rfc=%s, regimen_fiscal=%s, codigo_postal=%s, facturapi_validado=%s, facturapi_validado_fecha=NOW() WHERE id=%s",
            (cliente_facturapi["tax_id"], cliente_facturapi.get("tax_system"), zip_code, int(es_valido), cliente_id)
        )
    else:
        cursor.execute(
            "UPDATE clientes SET facturapi_validado=%s, facturapi_validado_fecha=NOW() WHERE id=%s",
            (int(es_valido), cliente_id)
        )
    db.commit()
    cursor.close()
    db.close()

    resultado["facturapi_validado"] = es_valido
    return resultado


class DetalleVenta(BaseModel):
    articulo_id: int
    cantidad: int
    precio_unitario: float
    imei: Optional[str] = None  # Si aplica

class Venta(BaseModel):
    cliente_id: int
    fecha: Optional[str] = None
    folio: Optional[str] = None
    referencia: Optional[str] = None
    fecha_envio: Optional[str] = None
    terminos_pago: Optional[str] = None
    metodo_entrega: Optional[str] = None
    vendedor: Optional[str] = None
    almacen: Optional[str] = None
    descuento: Optional[float] = 0
    notas_cliente: Optional[str] = ""
    terminos_condiciones: Optional[str] = ""
    # Indica si el cliente requiere factura (para IVA en PDF/consultas)
    requiereFactura: Optional[bool] = False
    total: float
    observaciones: Optional[str] = ""
    articulos: list[DetalleVenta]
    rfc: Optional[str] = None  # nuevo campo opcional

@app.post("/ventas")
def crear_venta(venta: Venta):
    db = get_db_connection()
    cursor = db.cursor()

    # Normaliza fecha a formato MySQL DATETIME
    try:
        if venta.fecha:
            fecha = str(venta.fecha).replace("T", " ")[:19]
        else:
            fecha = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        fecha = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    try:
        # --- FOLIO GENERATION (SAFE, UNIQUE) ---
        cursor.execute("LOCK TABLES ventas WRITE")
        cursor.execute("SELECT folio FROM ventas WHERE folio LIKE 'SERVICIO-%' ORDER BY id DESC LIMIT 1")
        last_folio_row = cursor.fetchone()
        if last_folio_row and last_folio_row[0]:
            import re
            match = re.match(r"SERVICIO-(\d+)", last_folio_row[0])
            last_num = int(match.group(1)) if match else 0
        else:
            last_num = 0
        new_folio = f"SERVICIO-{str(last_num + 1).zfill(5)}"
        cursor.execute("UNLOCK TABLES")
        # --- END FOLIO GENERATION ---

        cursor.execute(
            """
            INSERT INTO ventas
            (cliente_id, fecha, folio, referencia, fecha_envio, terminos_pago, metodo_entrega, vendedor, almacen, descuento, notas_cliente, terminos_condiciones, total, observaciones, requiere_factura)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                venta.cliente_id, fecha, new_folio, venta.referencia, venta.fecha_envio, venta.terminos_pago,
                venta.metodo_entrega, venta.vendedor, venta.almacen, venta.descuento, venta.notas_cliente,
                venta.terminos_condiciones, venta.total, venta.observaciones, int(1 if getattr(venta, "requiereFactura", False) else 0)
            )
        )
        venta_id = cursor.lastrowid

        for item in venta.articulos:
            # Obtener el tipo de artículo
            cursor.execute("SELECT tipo FROM articulos WHERE id=%s", (item.articulo_id,))
            tipo_row = cursor.fetchone()
            tipo = tipo_row[0].lower() if tipo_row and tipo_row[0] else ""

            # Validar duplicado de IMEI solo si no es servicio y tiene IMEI
            if tipo != "servicio" and getattr(item, "imei", None):
                cursor.execute("SELECT COUNT(*) FROM detalle_venta WHERE imei=%s", (item.imei,))
                if cursor.fetchone()[0] > 0:
                    raise HTTPException(status_code=400, detail=f"El IMEI {item.imei} ya fue vendido.")

            cursor.execute(
                "INSERT INTO detalle_venta (venta_id, articulo_id, cantidad, precio_unitario, subtotal, imei) VALUES (%s, %s, %s, %s, %s, %s)",
                (venta_id, item.articulo_id, item.cantidad, item.precio_unitario, item.cantidad * item.precio_unitario, getattr(item, "imei", None))
            )

        # Confirma la transacción
        db.commit()
    except HTTPException:
        db.rollback()
        cursor.close()
        db.close()
        raise
    except Exception as e:
        db.rollback()
        cursor.close()
        db.close()
        raise HTTPException(status_code=500, detail=f"Error al crear venta: {str(e)}")
    finally:
        try:
            cursor.execute("UNLOCK TABLES")
        except Exception:
            pass
        try:
            cursor.close()
        except Exception:
            pass
        try:
            db.close()
        except Exception:
            pass

    return {"message": "Venta registrada exitosamente", "venta_id": venta_id, "folio": new_folio}

@app.get("/ventas")
def listar_ventas(request: Request = None):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute(
        """
        SELECT v.*, c.nombre as cliente_nombre
        FROM ventas v
        LEFT JOIN clientes c ON v.cliente_id = c.id
        ORDER BY v.fecha DESC
        """
    )
    ventas = cursor.fetchall()
    for v in ventas:
        try:
            v["requiereFactura"] = bool(v.get("requiere_factura", 0))
        except Exception:
            pass
        if 'rfc' not in v:
            v['rfc'] = None
        if v.get('constancia_path'):
            try:
                v['constancia_url'] = build_public_url(v['constancia_path'], request)
            except Exception:
                v['constancia_url'] = None
        else:
            v['constancia_url'] = None
    cursor.close()
    db.close()
    return ventas

@app.get("/ventas/{venta_id}/detalle")
def detalle_venta(venta_id: int):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("""
        SELECT dv.*, a.nombre as articulo_nombre
        FROM detalle_venta dv
        JOIN articulos a ON dv.articulo_id = a.id
        WHERE dv.venta_id = %s
    """, (venta_id,))
    detalle = cursor.fetchall()
    cursor.close()
    db.close()
    return detalle

@app.get("/articulos/todos")
def get_todos_articulos():
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT * FROM articulos")
    articulos = cursor.fetchall()
    cursor.close()
    db.close()
    return articulos

@app.delete("/ventas/{venta_id}")
def eliminar_venta(venta_id: int):
    db = get_db_connection()
    cursor = db.cursor()
    try:
        # 1. Eliminar reportes_servicio relacionados
        cursor.execute("SELECT id FROM venta_tecnico WHERE venta_id = %s", (venta_id,))
        asignaciones = cursor.fetchall()
        asignacion_ids = [row[0] for row in asignaciones]
        if asignacion_ids:
            format_strings = ','.join(['%s'] * len(asignacion_ids))
            cursor.execute(f"DELETE FROM reportes_servicio WHERE asignacion_id IN ({format_strings})", tuple(asignacion_ids))
        # 2. Eliminar detalle_venta
        cursor.execute("DELETE FROM detalle_venta WHERE venta_id = %s", (venta_id,))
        # 3. Eliminar venta_tecnico
        cursor.execute("DELETE FROM venta_tecnico WHERE venta_id = %s", (venta_id,))
        # 4. Eliminar venta principal
        cursor.execute("DELETE FROM ventas WHERE id = %s", (venta_id,))
        db.commit()
    except Exception as e:
        db.rollback()
        cursor.close()
        db.close()
        raise HTTPException(status_code=500, detail=f"Error al eliminar venta: {str(e)}")
    cursor.close()
    db.close()
    return {"message": f"Venta {venta_id} eliminada correctamente"}

# MODELO UBICACION
class Ubicacion(BaseModel):
    id: int
    nombre: str
    descripcion: str = ""
    encargado: str = ""
    telefonos: list[str] = []
    correo: str = ""
    direccion: str = ""
    capacidad_maxima: int = 0
    estado: str = "activa"  # activa/inactiva

@app.get("/ubicaciones")
def get_ubicaciones():
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("""
        SELECT 
            id, 
            nombre, 
            descripcion, 
            encargado, 
            telefonos, 
            correo, 
            direccion, 
            capacidad_maxima, 
            estado
        FROM ubicaciones
    """)
    ubicaciones = cursor.fetchall()
    # Si telefonos es string, conviértelo a lista
    for u in ubicaciones:
        if isinstance(u.get("telefonos"), str):
            try:
                import json
                u["telefonos"] = json.loads(u["telefonos"])
            except Exception:
                u["telefonos"] = [u["telefonos"]]
    cursor.close()
    db.close()
    return ubicaciones

@app.post("/ubicaciones")
def add_ubicacion(ubicacion: Ubicacion):
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute(
        "INSERT INTO ubicaciones (nombre, descripcion, encargado, telefonos, correo, direccion, capacidad_maxima, estado) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (
            ubicacion.nombre,
            ubicacion.descripcion,
            ubicacion.encargado,
            json.dumps(ubicacion.telefonos),
            ubicacion.correo,
            ubicacion.direccion,
            ubicacion.capacidad_maxima,
            ubicacion.estado
        )
    )
    db.commit()
    cursor.close()
    db.close()
    return {"message": "Ubicación registrada exitosamente"}

@app.put("/ubicaciones/{ubicacion_id}")
def update_ubicacion(ubicacion_id: int, ubicacion: Ubicacion):
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute(
        "UPDATE ubicaciones SET nombre=%s, descripcion=%s, encargado=%s, telefonos=%s, correo=%s, direccion=%s, capacidad_maxima=%s, estado=%s WHERE id=%s",
        (
            ubicacion.nombre,
            ubicacion.descripcion,
            ubicacion.encargado,
            json.dumps(ubicacion.telefonos),
            ubicacion.correo,
            ubicacion.direccion,
            ubicacion.capacidad_maxima,
            ubicacion.estado,
            ubicacion_id
        )
    )
    db.commit()
    cursor.close()
    db.close()
    return {"message": "Ubicación actualizada"}

@app.delete("/ubicaciones/{ubicacion_id}")
def delete_ubicacion(ubicacion_id: int):
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute("DELETE FROM ubicaciones WHERE id=%s", (ubicacion_id,))
    db.commit()
    cursor.close()
    db.close()
    return {"message": "Ubicación eliminada"}

from typing import List

class AsignarIMEIsUbicacionRequest(BaseModel):
    imeis: List[str]

@app.get("/ubicaciones/{ubicacion_id}/imeis")
def get_imeis_por_ubicacion(ubicacion_id: int):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("""
        SELECT i.*, a.nombre as articulo_nombre, a.sku as sku
        FROM imeis i
        LEFT JOIN articulos a ON i.articulo_nombre = a.nombre
        WHERE i.ubicacion_id = %s
    """, (ubicacion_id,))
    imeis = cursor.fetchall()
    cursor.close()
    db.close()
    return imeis

@app.post("/ubicaciones/{ubicacion_id}/asignar-imeis")
def asignar_imeis_a_ubicacion(ubicacion_id: int, data: AsignarIMEIsUbicacionRequest, current=Depends(require_inventario)):
    db = get_db_connection()
    cursor = db.cursor()
    for imei in data.imeis:
        cursor.execute("UPDATE imeis SET ubicacion_id=%s WHERE imei=%s", (ubicacion_id, imei))
    db.commit()
    cursor.close()
    db.close()
    return {"message": "IMEIs asignados a la ubicación"}

@app.post("/ubicaciones/{ubicacion_id}/remover-imeis")
def remover_ubicacion(ubicacion_id: int, data: AsignarIMEIsUbicacionRequest, current=Depends(require_inventario)):
    db = get_db_connection()
    cursor = db.cursor()
    for imei in data.imeis:
        cursor.execute("UPDATE imeis SET ubicacion_id=NULL WHERE imei=%s AND ubicacion_id=%s", (imei, ubicacion_id))
    db.commit()
    cursor.close()
    db.close()
    return {"message": "IMEIs removidos de la ubicación"}

class TransferirIMEIsRequest(BaseModel):
    imeis: List[str]
    destino_id: int

@app.post("/ubicaciones/transferir-imeis")
def transferir_imeis(request: TransferirIMEIsRequest, current=Depends(require_inventario)):
    db = get_db_connection()
    cursor = db.cursor()
    if request.imeis:
        placeholders = ','.join(['%s'] * len(request.imeis))
        cursor.execute(
            f"UPDATE imeis SET ubicacion_id=%s WHERE imei IN ({placeholders})",
            (request.destino_id, *request.imeis)
        )
    db.commit()
    cursor.close()
    db.close()
    return {"message": "IMEIs transferidos correctamente"}

@app.get("/buscar-imei")
def buscar_imei(digitos: str):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    query = """
        SELECT i.imei, i.articulo_nombre, a.sku, i.status, u.nombre as ubicacion
        FROM imeis i
        LEFT JOIN ubicaciones u ON i.ubicacion_id = u.id
        LEFT JOIN articulos a ON i.articulo_nombre = a.nombre
        WHERE i.imei LIKE %s
    """
    cursor.execute(query, ('%' + digitos,))
    resultados = cursor.fetchall()
    cursor.close()
    db.close()
    return resultados

class BuscarImeisBulkRequest(BaseModel):
    imeis: list[str]

@app.post("/buscar-imeis-bulk")
def buscar_imeis_bulk(data: BuscarImeisBulkRequest):
    """Igual que /buscar-imei pero para muchos IMEIs exactos de una sola vez
    (ej. enriquecer un datatable de cientos de filas sin un request por fila)."""
    imeis = [i for i in dict.fromkeys(data.imeis) if i]
    if not imeis:
        return []
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    placeholders = ','.join(['%s'] * len(imeis))
    cursor.execute(f"""
        SELECT i.imei, i.articulo_nombre, a.sku, i.status, u.nombre as ubicacion
        FROM imeis i
        LEFT JOIN ubicaciones u ON i.ubicacion_id = u.id
        LEFT JOIN articulos a ON i.articulo_nombre = a.nombre
        WHERE i.imei IN ({placeholders})
    """, tuple(imeis))
    resultados = cursor.fetchall()
    cursor.close()
    db.close()
    return resultados

@app.post("/imeis/{imei}/devolver")
def devolver_imei(imei: str, data: dict = Body(...), current=Depends(require_inventario)):
    motivo = data.get("motivo")
    usuario = data.get("usuario", "sistema")
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT articulo_id FROM imeis WHERE imei=%s", (imei,))
    row = cursor.fetchone()
    articulo_id = row["articulo_id"] if row else None
    articulo_nombre = ""
    if articulo_id:
        cursor.execute("SELECT nombre FROM articulos WHERE id=%s", (articulo_id,))
        art = cursor.fetchone()
        articulo_nombre = art["nombre"] if art else ""
    cursor.execute(
        "UPDATE imeis SET status='Devuelto', motivo_devolucion=%s WHERE imei=%s",
        (motivo, imei)
    )
    db.commit()
    cursor.close()
    db.close()
    registrar_movimiento(usuario, "devolucion", articulo_id, articulo_nombre, imei, None, None, motivo)
    return {"message": "IMEI marcado como devuelto"}

@app.post("/articulos/sincronizar-stock-imeis")
def sincronizar_stock_articulos():
    db = get_db_connection()
    cursor = db.cursor()
    # Actualiza el stock de todos los artículos según la cantidad de IMEIs disponibles o devueltos
    cursor.execute("""
        UPDATE articulos a
        SET stock = (
            SELECT COUNT(*) FROM imeis i
            WHERE i.articulo_id = a.id AND i.status IN ('Disponible', 'Devuelto')
        )
    """)
    db.commit()
    cursor.close()
    db.close()
    return {"message": "Stock de artículos sincronizado con IMEIs"}

@app.post("/ventas/{venta_id}/asignar-tecnico")
def asignar_tecnico_venta(venta_id: int, data: dict = Body(...)):
    """
    Acepta payload extendido:
    {
      tecnico_id, fecha_servicio, hora_servicio?, direccion?, cp?, link_ubicacion?, cliente_info?{telefonos,usuario,plataforma,descripcion}
    }
    Guarda lo que haya disponible. Si la tabla no tiene aún las columnas nuevas, intenta insert básico.
    """
    tecnico_id = data.get("tecnico_id")
    fecha_servicio = data.get("fecha_servicio")
    hora_servicio = data.get("hora_servicio")  # sigue siendo hora de inicio
    hora_fin = data.get("hora_fin")  # ahora se guarda como string, igual que hora_servicio
    direccion = data.get("direccion")
    cp = data.get("cp")
    link_ubicacion = data.get("link_ubicacion")
    cliente_info = data.get("cliente_info") or {}
    cliente_info_json = json.dumps(cliente_info) if cliente_info else None

    if not tecnico_id or not fecha_servicio:
        raise HTTPException(status_code=400, detail="tecnico_id y fecha_servicio son obligatorios")

    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute(
        """
        INSERT INTO venta_tecnico
            (venta_id, tecnico_id, fecha_servicio, hora_servicio, hora_fin, direccion, cp, link_ubicacion, cliente_info)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON DUPLICATE KEY UPDATE
            tecnico_id=VALUES(tecnico_id),
            fecha_servicio=VALUES(fecha_servicio),
            hora_servicio=VALUES(hora_servicio),
            hora_fin=VALUES(hora_fin),
            direccion=VALUES(direccion),
            cp=VALUES(cp),
            link_ubicacion=VALUES(link_ubicacion),
            cliente_info=VALUES(cliente_info),
            fecha_asignacion=NOW()
        """,
        (venta_id, tecnico_id, fecha_servicio, hora_servicio, hora_fin, direccion, cp, link_ubicacion, cliente_info_json)
    )
    db.commit()
    cursor.close()
    db.close()
    return {"message": "Técnico asignado/actualizado", "upsert": True, "extended": bool(hora_servicio or direccion or cp or link_ubicacion or cliente_info)}

@app.get("/ventas/{venta_id}/tecnico")
def get_tecnico_venta(venta_id: int):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("""
        SELECT u.* FROM venta_tecnico vt
        JOIN usuarios u ON vt.tecnico_id = u.id
        WHERE vt.venta_id = %s
        ORDER BY vt.fecha_asignacion DESC LIMIT 1
    """, (venta_id,))
    tecnico = cursor.fetchone()
    cursor.close()
    db.close()
    return tecnico

@app.delete("/ventas/{venta_id}/asignar-tecnico")
def eliminar_asignacion_tecnico(venta_id: int):
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute("DELETE FROM venta_tecnico WHERE venta_id = %s", (venta_id,))
    db.commit()
    cursor.close()
    db.close()
    return {"message": "Asignación eliminada"}

@app.get("/asignaciones-tecnicos")
def get_asignaciones_tecnicos():
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("""
        SELECT vt.id,
               vt.fecha_servicio,
               vt.hora_servicio,
               vt.hora_fin,
               vt.direccion,
               vt.cp,
               vt.link_ubicacion,
               vt.cliente_info,
               vt.venta_id,
               v.cliente_id,
               u.username as tecnico,
               v.fecha as fecha_venta
        FROM venta_tecnico vt
        JOIN usuarios u ON vt.tecnico_id = u.id
        JOIN ventas v ON vt.venta_id = v.id
    """)
    asignaciones = cursor.fetchall()
    cursor.close()
    db.close()
    return asignaciones

class ReporteServicio(BaseModel):
    # ...existing code...
    hora_fin: Optional[str] = None  # nuevo campo para hora final
    modelo_gps: str = ""
    ubicacion_gps: str = ""
    ubicacion_bloqueo: str = ""
    # ...existing code...
    asignacion_id: Optional[int] = None
    tipo_servicio: str
    lugar_instalacion: str = ""
    marca: str = ""
    submarca: str = ""
    modelo: str = ""
    placas: str = ""
    color: str = ""
    numero_economico: str = ""
    equipo_plan: str = ""
    imei: str = ""
    serie: str = ""
    accesorios: str = ""
    sim_proveedor: str = ""
    sim_serie: str = ""
    sim_instalador: str = ""
    sim_telefono: str = ""
    bateria: str = ""
    ignicion: str = ""
    corte: str = ""
    ubicacion_corte: str = ""
    observaciones: str = ""
    plataforma: str = ""
    usuario: str = ""
    subtotal: str = ""
    forma_pago: str = ""
    pagado: bool = False
    nombre_cliente: str = ""
    firma_cliente: str = ""
    nombre_instalador: str = ""
    firma_instalador: str = ""
    vendedor: str = ""
    total: float = 0
    monto_tecnico: float = 0
    viaticos: float = 0
    # NUEVO: soporte multi-instalación
    imeis_articulos: Optional[List[dict]] = None
    sim_series: Optional[List[str]] = None
    # NUEVO: indica si el reporte NO debe modificar el stock de IMEIs/SIMs (separados)
    no_modifica_stock: bool = False  # mantener por compatibilidad
    no_modifica_imei: bool = False
    no_modifica_sim: bool = False
    # NUEVO: campos para Cambio de Equipo y Cambio de Chip
    imei_devolver: str = ""  # IMEI que se devuelve en Cambio de Equipo
    sim_devolver: str = ""   # SIM que se devuelve en Cambio de Chip

@app.post("/reportes-servicio")
def add_reporte_servicio(reporte: ReporteServicio):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    
    # Permitir reportes con o sin asignacion_id
    folio_venta = None
    if getattr(reporte, "asignacion_id", None):
        # ...existing code para asignación...
        try:
            cursor.execute("SELECT id FROM reportes_servicio WHERE asignacion_id = %s", (reporte.asignacion_id,))
            existing_report = cursor.fetchone()
            if existing_report:
                cursor.close()
                db.close()
                raise HTTPException(status_code=400, detail=f"Ya existe un reporte de servicio para la asignación {reporte.asignacion_id}")
        except mysql.connector.Error as e:
            cursor.close()
            db.close()
            raise HTTPException(status_code=500, detail=f"Error al validar reporte existente: {str(e)}")
        try:
            cursor.execute("SELECT venta_id FROM venta_tecnico WHERE id=%s", (reporte.asignacion_id,))
            row = cursor.fetchone()
            if row and row.get("venta_id"):
                cursor.execute("SELECT folio FROM ventas WHERE id=%s", (row["venta_id"],))
                v = cursor.fetchone()
                folio_venta = v.get("folio") if v else None
        except Exception:
            folio_venta = None
    else:
        # Generar folio consecutivo para reportes sin asignación
        cursor.execute("SELECT folio FROM reportes_servicio WHERE folio LIKE 'SERVICIO-%' ORDER BY id DESC LIMIT 1")
        last_folio_row = cursor.fetchone()
        if last_folio_row and last_folio_row.get("folio"):
            import re
            match = re.match(r"SERVICIO-(\d+)", last_folio_row["folio"])
            last_num = int(match.group(1)) if match else 0
        else:
            last_num = 0
        folio_venta = f"SERVICIO-{str(last_num + 1).zfill(5)}"
    
    # Serializar campos JSON si vienen en el payload
    imeis_json = json.dumps(reporte.imeis_articulos) if getattr(reporte, "imeis_articulos", None) is not None else None
    sim_json = json.dumps(reporte.sim_series) if getattr(reporte, "sim_series", None) is not None else None
    
    # Buscar nombre del cliente y técnico si no vienen en el payload
    nombre_cliente = reporte.nombre_cliente
    if not nombre_cliente and getattr(reporte, "cliente_id", None):
        cursor.execute("SELECT nombre FROM clientes WHERE id=%s", (reporte.cliente_id,))
        row = cursor.fetchone()
        nombre_cliente = row["nombre"] if row else ""
    nombre_instalador = reporte.nombre_instalador
    try:
        cursor.execute(
        """
        INSERT INTO reportes_servicio (
            asignacion_id, folio, tipo_servicio, lugar_instalacion, marca, submarca, modelo, placas, color, numero_economico,
            equipo_plan, imei, serie, accesorios, sim_proveedor, sim_serie, sim_instalador, sim_telefono, bateria,
            ignicion, corte, ubicacion_corte, modelo_gps, ubicacion_gps, ubicacion_bloqueo, observaciones, plataforma,
            usuario, subtotal, forma_pago, pagado, nombre_cliente, firma_cliente, nombre_instalador, firma_instalador,
            vendedor, total, monto_tecnico, viaticos, imeis_articulos, sim_series, hora_fin, imei_devolver, sim_devolver
        ) VALUES (
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s, %s
        )
        """,
        (
            getattr(reporte, "asignacion_id", None), folio_venta, reporte.tipo_servicio, reporte.lugar_instalacion, reporte.marca, reporte.submarca,
            reporte.modelo, reporte.placas, reporte.color, reporte.numero_economico, reporte.equipo_plan,
            reporte.imei, reporte.serie, reporte.accesorios, reporte.sim_proveedor, reporte.sim_serie,
            reporte.sim_instalador, reporte.sim_telefono, reporte.bateria, reporte.ignicion, reporte.corte,
            reporte.ubicacion_corte, reporte.modelo_gps, reporte.ubicacion_gps, reporte.ubicacion_bloqueo,
            reporte.observaciones, reporte.plataforma, reporte.usuario, reporte.subtotal,
            reporte.forma_pago, int(reporte.pagado), nombre_cliente, reporte.firma_cliente,
            nombre_instalador, reporte.firma_instalador, reporte.vendedor, reporte.total,
            reporte.monto_tecnico, reporte.viaticos, imeis_json, sim_json, reporte.hora_fin,
            reporte.imei_devolver or None, reporte.sim_devolver or None
        )
    )
    except mysql.connector.IntegrityError as e:
        cursor.close()
        db.close()
        if "idx_unique_asignacion" in str(e) or "Duplicate entry" in str(e):
            raise HTTPException(status_code=400, detail=f"Ya existe un reporte de servicio para la asignación {reporte.asignacion_id}")
        else:
            raise HTTPException(status_code=500, detail=f"Error de integridad en la base de datos: {str(e)}")
    except mysql.connector.Error as e:
        cursor.close()
        db.close()
        raise HTTPException(status_code=500, detail=f"Error al guardar reporte de servicio: {str(e)}")
    # NUEVO: marcar IMEIs y SIMs involucrados como "Vendido"
    nuevo_id = cursor.lastrowid
    imeis_a_vender = set()
    sims_a_vender = set()
    
    # Obtener flags separados para IMEI y SIM
    # Primero revisar si hay flag legacy no_modifica_stock (para compatibilidad)
    no_modifica_stock_legacy = getattr(reporte, 'no_modifica_stock', False)
    no_modifica_imei = getattr(reporte, 'no_modifica_imei', False) or no_modifica_stock_legacy
    no_modifica_sim = getattr(reporte, 'no_modifica_sim', False) or no_modifica_stock_legacy
    
    def _add_imei(v):
        vv = (v or '').strip()
        if vv:
            imeis_a_vender.add(vv)
    
    def _add_sim(v):
        vv = (v or '').strip()
        if vv:
            sims_a_vender.add(vv)
    
    try:
        # Solo recolectar IMEIs si no está marcado no_modifica_imei
        if not no_modifica_imei:
            _add_imei(reporte.imei)
            if getattr(reporte, 'imeis_articulos', None):
                for li in (reporte.imeis_articulos or []):
                    try:
                        for im in (li.get('imeis') or []):
                            _add_imei(im)
                    except Exception:
                        continue
        
        # Solo recolectar SIMs si no está marcado no_modifica_sim
        if not no_modifica_sim:
            _add_sim(reporte.sim_serie)
            if getattr(reporte, 'imeis_articulos', None):
                for li in (reporte.imeis_articulos or []):
                    try:
                        for s in (li.get('sims') or []):
                            _add_sim(s)
                    except Exception:
                        continue
            if getattr(reporte, 'sim_series', None):
                for s in (reporte.sim_series or []):
                    _add_sim(s)
    except Exception:
        pass
    
    # Combinar todos los items a actualizar
    todos_a_vender = imeis_a_vender | sims_a_vender

    imeis_actualizados = 0
    if todos_a_vender:
        cur2 = db.cursor()
        try:
            cur2.executemany(
                "UPDATE imeis SET status='Vendido' WHERE imei=%s",
                [(i,) for i in todos_a_vender]
            )
            imeis_actualizados = cur2.rowcount or 0
        finally:
            cur2.close()
        # Registrar movimientos por cada IMEI/SIM actualizado
        try:
            cur3 = db.cursor(dictionary=True)
            usuario_evt = getattr(reporte, 'usuario', None) or 'sistema'
            for imei_val in todos_a_vender:
                try:
                    cur3.execute("SELECT articulo_id, articulo_nombre FROM imeis WHERE imei=%s", (imei_val,))
                    row = cur3.fetchone() or {}
                    # CAMBIO: Consumir resultados pendientes
                    cur3.fetchall()
                    articulo_id = row.get('articulo_id')
                    articulo_nombre = row.get('articulo_nombre') or ''
                    try:
                        registrar_movimiento(usuario_evt, 'instalacion', articulo_id, articulo_nombre, imei_val, None, None, f'reporte_servicio_id={nuevo_id}')
                    except Exception:
                        pass
                except Exception:
                    continue
            cur3.close()
        except Exception:
            pass

    db.commit()
    # Sincronizar stock de artículos tras marcar IMEIs/SIM como vendidos
    try:
        sincronizar_stock_articulos()
    except Exception:
        pass
    
    # NUEVO: Lógica para Cambio de Equipo - devolver IMEI al stock
    imei_devuelto = False
    if reporte.tipo_servicio == 'Cambio de Equipo' and reporte.imei_devolver:
        try:
            cur_dev = db.cursor()
            # Marcar el IMEI devuelto como 'Devuelto' (disponible nuevamente)
            cur_dev.execute(
                "UPDATE imeis SET status='Devuelto' WHERE imei=%s",
                (reporte.imei_devolver,)
            )
            db.commit()
            imei_devuelto = cur_dev.rowcount > 0
            cur_dev.close()
            # Registrar movimiento de devolución
            if imei_devuelto:
                try:
                    cur_info = db.cursor(dictionary=True)
                    cur_info.execute("SELECT articulo_id, articulo_nombre FROM imeis WHERE imei=%s", (reporte.imei_devolver,))
                    row_info = cur_info.fetchone() or {}
                    # CAMBIO: Consumir resultados pendientes
                    cur_info.fetchall()
                    cur_info.close()
                    registrar_movimiento(
                        reporte.usuario or 'sistema',
                        'devolucion_cambio_equipo',
                        row_info.get('articulo_id'),
                        row_info.get('articulo_nombre', ''),
                        reporte.imei_devolver,
                        None, None,
                        f'reporte_servicio_id={nuevo_id}'
                    )
                except Exception:
                    pass
        except Exception:
            pass
    
    cursor.close()
    db.close()
    return {
        "message": "Reporte de servicio creado exitosamente",
        "reporte_id": nuevo_id,
        "imeis_actualizados": imeis_actualizados,
        "imei_devuelto": imei_devuelto,
        "tipo_servicio": reporte.tipo_servicio
    }
@app.get("/reportes-servicio")
def get_reporte_servicio(asignacion_id: int = Query(...)):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT * FROM reportes_servicio WHERE asignacion_id = %s", (asignacion_id,))
    reporte = cursor.fetchone()
    cursor.close()
    db.close()
    
    if not reporte:
        raise HTTPException(status_code=404, detail=f"No se encontró reporte de servicio para la asignación {asignacion_id}")
    
    # Deserializar JSON si aplica
    try:
        if isinstance(reporte.get("imeis_articulos"), str):
            reporte["imeis_articulos"] = json.loads(reporte["imeis_articulos"]) if reporte["imeis_articulos"] else []
    except Exception:
        pass
    try:
        if isinstance(reporte.get("sim_series"), str):
            reporte["sim_series"] = json.loads(reporte["sim_series"]) if reporte["sim_series"] else []
    except Exception:
        pass
    return reporte

# NUEVO: detalle por ID
@app.get("/reportes-servicio/{reporte_id}")
def get_reporte_servicio_por_id(reporte_id: int):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT * FROM reportes_servicio WHERE id = %s", (reporte_id,))
    reporte = cursor.fetchone()
    cursor.close()
    db.close()
    if reporte:
        try:
            if isinstance(reporte.get("imeis_articulos"), str):
                reporte["imeis_articulos"] = json.loads(reporte["imeis_articulos"]) if reporte["imeis_articulos"] else []
        except Exception:
            pass
        try:
            if isinstance(reporte.get("sim_series"), str):
                reporte["sim_series"] = json.loads(reporte["sim_series"]) if reporte["sim_series"] else []
        except Exception:
            pass
    return reporte

@app.get("/reportes-servicio-todos")
def get_reportes_servicio_todos():
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT * FROM reportes_servicio ORDER BY id DESC")
    reportes = cursor.fetchall()
    cursor.close()
    db.close()
    # Deserializar JSON en colección y asegurar campo vendedor
    for rep in reportes or []:
        try:
            if isinstance(rep.get("imeis_articulos"), str):
                rep["imeis_articulos"] = json.loads(rep["imeis_articulos"]) if rep["imeis_articulos"] else []
        except Exception:
            pass
        try:
            if isinstance(rep.get("sim_series"), str):
                rep["sim_series"] = json.loads(rep["sim_series"]) if rep["sim_series"] else []
        except Exception:
            pass
        if "vendedor" not in rep:
            rep["vendedor"] = ""
    return reportes

class ReordenarReportesRequest(BaseModel):
    orden: List[dict]  # [{id: int, orden: int}, ...]


@app.put("/reportes-servicio/reordenar")
def reordenar_reportes_servicio(data: ReordenarReportesRequest):
    """Guarda el orden manual de la lista de reportes (flechas subir/bajar) —
    orden_manual bajo, aparece primero. Filas sin valor (nunca reordenadas)
    conservan su orden original. Registrado ANTES de la ruta con parámetro
    {reporte_id} — Starlette machea rutas en orden de registro y, sin
    convertidor de tipo explícito, {reporte_id} acepta cualquier string
    incluyendo 'reordenar', por lo que si quedara después nunca se alcanzaría."""
    if not data.orden:
        raise HTTPException(status_code=400, detail="Se requiere 'orden'")
    db = get_db_connection()
    cursor = db.cursor()
    try:
        cursor.execute("ALTER TABLE reportes_servicio ADD COLUMN orden_manual INT NULL")
    except Exception:
        pass

    pares = [(item.get("id"), item.get("orden")) for item in data.orden
             if item.get("id") is not None and item.get("orden") is not None]
    if not pares:
        cursor.close(); db.close()
        raise HTTPException(status_code=400, detail="Sin pares id/orden válidos")

    # Un solo UPDATE con CASE en vez de un round-trip por fila — con cientos
    # de reportes el loop anterior tardaba varios segundos, esto es uno solo.
    ids = [rid for rid, _ in pares]
    case_sql = " ".join("WHEN %s THEN %s" for _ in pares)
    case_params = [v for par in pares for v in par]
    placeholders = ",".join(["%s"] * len(ids))
    sql = f"UPDATE reportes_servicio SET orden_manual = CASE id {case_sql} END WHERE id IN ({placeholders})"
    cursor.execute(sql, (*case_params, *ids))
    db.commit()
    cursor.close()
    db.close()
    return {"message": "Orden actualizado", "total": len(pares)}


@app.put("/reportes-servicio/{reporte_id}")
def update_reporte_servicio(reporte_id: int, reporte: dict):
    db = get_db_connection()
    cursor = db.cursor()
    for _col_sql in (
        "ALTER TABLE reportes_servicio ADD COLUMN plataforma_telefono VARCHAR(50) NULL",
        "ALTER TABLE reportes_servicio ADD COLUMN plataforma_cuenta VARCHAR(100) NULL",
        "ALTER TABLE reportes_servicio ADD COLUMN plataforma_consulta_estatus VARCHAR(20) NULL",
        "ALTER TABLE reportes_servicio ADD COLUMN plataforma_consulta_fecha DATETIME NULL",
    ):
        try:
            cursor.execute(_col_sql)
        except Exception:
            pass
    # Lista de columnas válidas según DESCRIBE reportes_servicio
    valid_columns = [
        "asignacion_id", "tipo_servicio", "lugar_instalacion", "marca", "submarca", "modelo", "placas", "color", "numero_economico", "equipo_plan", "imei", "serie", "accesorios", "sim_proveedor", "sim_serie", "sim_instalador", "sim_telefono", "bateria", "ignicion", "corte", "ubicacion_corte", "observaciones", "plataforma", "usuario", "subtotal", "total", "forma_pago", "pagado", "nombre_cliente", "firma_cliente", "nombre_instalador", "firma_instalador", "fecha", "monto_tecnico", "viaticos", "vendedor",
        # nuevas columnas para comprobantes
        "comprobante_path", "comprobante_estado", "aprobado_por", "aprobado_fecha",
        # NUEVO: columnas JSON
        "imeis_articulos", "sim_series",
        # Teléfono/cuenta de IOP/Tracksolid, cacheados al vuelo por el bot de
        # WhatsApp al crear el reporte (ya consulta la plataforma para
        # nombre_cliente/usuario) — evita que el frontend tenga que volver a
        # pegarle a IOP/Tracksolid por cada reporte.
        "plataforma_telefono", "plataforma_cuenta", "plataforma_consulta_estatus"
    ]

    vendedor_update = reporte.get("vendedor", None) if isinstance(reporte, dict) else None
    incluye_vendedor = isinstance(reporte, dict) and ("vendedor" in reporte)

    campos = []
    valores = []
    for k, v in reporte.items():
        if k in valid_columns:
            # Serializar JSON para columnas nuevas si viene como lista/dict
            if k in ("imeis_articulos", "sim_series") and v is not None and not isinstance(v, str):
                try:
                    v = json.dumps(v)
                except Exception:
                    pass
            campos.append(f"{k}=%s")
            valores.append(v)
            if k == "plataforma_consulta_estatus":
                campos.append("plataforma_consulta_fecha=NOW()")

    if not campos and not incluye_vendedor:
        cursor.close()
        db.close()
        raise HTTPException(status_code=400, detail="No hay campos válidos para actualizar.")

    if campos:
        valores.append(reporte_id)
        sql = f"UPDATE reportes_servicio SET {', '.join(campos)} WHERE id=%s"
        cursor.execute(sql, valores)

    # Si viene vendedor, se actualiza en la venta relacionada a la asignación del reporte.
    if incluye_vendedor:
        cursor.execute("SELECT asignacion_id FROM reportes_servicio WHERE id=%s", (reporte_id,))
        row_asig = cursor.fetchone()
        if row_asig and row_asig[0]:
            asignacion_id = row_asig[0]
            cursor.execute("SELECT venta_id FROM venta_tecnico WHERE id=%s", (asignacion_id,))
            row_venta = cursor.fetchone()
            if row_venta and row_venta[0]:
                cursor.execute("UPDATE ventas SET vendedor=%s WHERE id=%s", (vendedor_update, row_venta[0]))

    db.commit()
    cursor.close()
    db.close()
    return {"message": "Reporte actualizado"}


class PermisoPendienteRequest(BaseModel):
    tipo: str  # 'tecnico' | 'cliente'
    fecha_compromiso: str  # 'YYYY-MM-DD'
    usuario: Optional[str] = None


@app.put("/reportes-servicio/{reporte_id}/permiso-pendiente")
def marcar_permiso_pendiente(reporte_id: int, data: PermisoPendienteRequest):
    """Excusa temporalmente a un reporte de contar como 'pendiente' en las
    comisiones del vendedor (Comisiones.vue/DetalleComision.vue) — para
    cuando el atraso en subir el comprobante no es culpa del vendedor
    (Técnico no ha cobrado, o Cliente no ha pagado todavía).

    Ventana de negocio: solo se puede solicitar hasta el día 25 de CADA mes
    (tanto hoy como la fecha_compromiso elegida) — en la última semana del
    mes los pendientes ya deben resolverse para poder cerrar bien, no seguir
    pidiendo permisos nuevos. Al llegar la fecha_compromiso el reporte
    vuelve solo a contar como pendiente (estadoDeReporte en comisiones.js lo
    recalcula en vivo, sin cron) — pero queda marcado como 'permiso vencido'
    para que se sepa que ya tuvo una excusa y se le venció."""
    if data.tipo not in ("tecnico", "cliente"):
        raise HTTPException(status_code=400, detail="tipo inválido. Valores: tecnico, cliente")

    hoy = datetime.now(ZoneInfo("America/Mexico_City")).date()
    if hoy.day > 25:
        raise HTTPException(status_code=400, detail="Fuera de ventana: los permisos de pendiente solo se pueden solicitar hasta el día 25 de cada mes.")

    try:
        fecha_compromiso = datetime.strptime(data.fecha_compromiso, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="fecha_compromiso inválida, usa formato YYYY-MM-DD")

    limite_mes = hoy.replace(day=25)
    if fecha_compromiso < hoy or fecha_compromiso > limite_mes:
        raise HTTPException(
            status_code=400,
            detail=f"fecha_compromiso debe estar entre hoy ({hoy.isoformat()}) y el día 25 de este mes ({limite_mes.isoformat()})."
        )

    db = _get_db()
    cursor = db.cursor()
    for _col_sql in (
        "ALTER TABLE reportes_servicio ADD COLUMN permiso_pendiente_tipo VARCHAR(20) NULL",
        "ALTER TABLE reportes_servicio ADD COLUMN permiso_pendiente_fecha DATE NULL",
        "ALTER TABLE reportes_servicio ADD COLUMN permiso_pendiente_por VARCHAR(100) NULL",
        "ALTER TABLE reportes_servicio ADD COLUMN permiso_pendiente_marcado_fecha DATETIME NULL",
    ):
        try:
            cursor.execute(_col_sql)
        except Exception:
            pass
    cursor.execute(
        """UPDATE reportes_servicio
           SET permiso_pendiente_tipo=%s, permiso_pendiente_fecha=%s,
               permiso_pendiente_por=%s, permiso_pendiente_marcado_fecha=NOW()
           WHERE id=%s""",
        (data.tipo, fecha_compromiso.isoformat(), data.usuario, reporte_id)
    )
    if cursor.rowcount == 0:
        cursor.close(); db.close()
        raise HTTPException(status_code=404, detail="Reporte no encontrado")
    db.commit()
    cursor.close()
    db.close()
    return {"message": "Permiso de pendiente marcado", "reporte_id": reporte_id, "tipo": data.tipo, "fecha_compromiso": fecha_compromiso.isoformat()}


@app.delete("/reportes-servicio/{reporte_id}/permiso-pendiente")
def quitar_permiso_pendiente(reporte_id: int):
    """Deshace un permiso de pendiente marcado por error."""
    db = _get_db()
    cursor = db.cursor()
    cursor.execute(
        """UPDATE reportes_servicio
           SET permiso_pendiente_tipo=NULL, permiso_pendiente_fecha=NULL,
               permiso_pendiente_por=NULL, permiso_pendiente_marcado_fecha=NULL
           WHERE id=%s""",
        (reporte_id,)
    )
    if cursor.rowcount == 0:
        cursor.close(); db.close()
        raise HTTPException(status_code=404, detail="Reporte no encontrado")
    db.commit()
    cursor.close()
    db.close()
    return {"message": "Permiso de pendiente quitado", "reporte_id": reporte_id}


def _primer_imei_reporte(r: dict) -> Optional[str]:
    """Mismo criterio que imeisDeReporte() del frontend: imei suelto primero,
    si no hay busca en imeis_articulos[].imeis — a diferencia de
    _identificadores_reporte() esto NO mezcla SIMs, porque aquí se necesita
    específicamente un IMEI para consultar la plataforma (IOP/Tracksolid)."""
    imei = (r.get('imei') or '').strip()
    if imei:
        return imei
    ia = r.get('imeis_articulos')
    if isinstance(ia, (str, bytes)):
        try:
            ia = json.loads(ia)
        except Exception:
            ia = None
    if isinstance(ia, list):
        for grupo in ia:
            for im in (grupo.get('imeis') or []):
                if im:
                    return im.strip()
    return None


def _extraer_telefono_dispositivo(item: dict, plataforma: str) -> str:
    """IOP y Tracksolid guardan el teléfono en lugares distintos — mismo
    criterio que extraerTelefonoContacto() del frontend (plataformasService.js):
    IOP: item.account.contactTel · Tracksolid: item.sim (driverPhone
    siempre viene vacío en la práctica)."""
    if not item:
        return ''
    if plataforma == 'iop':
        account = item.get('account') if isinstance(item.get('account'), dict) else {}
        return account.get('contactTel') or ''
    if plataforma == 'tracksolid':
        return item.get('sim') or item.get('driverPhone') or ''
    return ''


def _extraer_cuenta_dispositivo(item: dict, plataforma: str) -> str:
    """Mismo criterio que extraerCuentaDispositivo() del frontend: IOP trae
    la cuenta anidada en account.accountName, Tracksolid la trae plana en account."""
    if not item:
        return ''
    if plataforma == 'iop':
        account = item.get('account') if isinstance(item.get('account'), dict) else {}
        return account.get('accountName') or ''
    if plataforma == 'tracksolid':
        return item.get('account') or ''
    return ''


class ConsultarPlataformaDatosRequest(BaseModel):
    ids: List[int]


@app.post("/reportes-servicio/consultar-plataforma-datos")
def consultar_plataforma_datos_reportes(data: ConsultarPlataformaDatosRequest):
    """Teléfono/cuenta del dispositivo en IOP/Tracksolid — no vive en el
    reporte (solo en la plataforma), así que la PRIMERA vez que se pide un
    reporte se consulta en vivo y se cachea en su propia fila; de ahí en
    adelante sale directo de la BD, sin volver a pegarle a IOP/Tracksolid.
    Se distinguen 4 estatus: 'ok' (encontrado, telefono/cuenta pueden venir
    vacíos si así vienen del origen), 'vacio' (la plataforma no encontró el
    dispositivo), 'error' (falló la consulta), 'sin_plataforma'/'sin_imei'
    (el reporte no trae datos suficientes para intentar)."""
    if not data.ids:
        raise HTTPException(status_code=400, detail="Se requiere 'ids'")

    db = _get_db()
    cursor = db.cursor(dictionary=True)
    for _col_sql in (
        "ALTER TABLE reportes_servicio ADD COLUMN plataforma_telefono VARCHAR(50) NULL",
        "ALTER TABLE reportes_servicio ADD COLUMN plataforma_cuenta VARCHAR(100) NULL",
        "ALTER TABLE reportes_servicio ADD COLUMN plataforma_consulta_estatus VARCHAR(20) NULL",
        "ALTER TABLE reportes_servicio ADD COLUMN plataforma_consulta_fecha DATETIME NULL",
    ):
        try:
            cursor.execute(_col_sql)
        except Exception:
            pass

    placeholders = ','.join(['%s'] * len(data.ids))
    cursor.execute(
        f"SELECT id, imei, imeis_articulos, plataforma, plataforma_telefono, plataforma_cuenta, "
        f"plataforma_consulta_estatus FROM reportes_servicio WHERE id IN ({placeholders})",
        tuple(data.ids)
    )
    reportes = cursor.fetchall()
    cursor.close()

    resultados = []
    for r in reportes:
        if r.get('plataforma_consulta_estatus'):
            resultados.append({
                "id": r['id'], "telefono": r.get('plataforma_telefono') or '',
                "cuenta": r.get('plataforma_cuenta') or '', "estatus": r['plataforma_consulta_estatus'],
            })
            continue

        plataforma = (r.get('plataforma') or '').strip().lower()
        if plataforma not in ('iop', 'tracksolid'):
            estatus, telefono, cuenta = 'sin_plataforma', '', ''
        else:
            imei = _primer_imei_reporte(r)
            if not imei:
                estatus, telefono, cuenta = 'sin_imei', '', ''
            else:
                try:
                    if plataforma == 'iop':
                        devices = _get_iop_client().search_devices(imei)
                    else:
                        devices = _get_tracksolid_client().search_devices(imei)
                except Exception:
                    devices = None
                if devices is None:
                    estatus, telefono, cuenta = 'error', '', ''
                elif not devices:
                    estatus, telefono, cuenta = 'vacio', '', ''
                else:
                    telefono = _extraer_telefono_dispositivo(devices[0], plataforma)
                    cuenta = _extraer_cuenta_dispositivo(devices[0], plataforma)
                    estatus = 'ok'

        cur2 = db.cursor()
        cur2.execute(
            "UPDATE reportes_servicio SET plataforma_telefono=%s, plataforma_cuenta=%s, "
            "plataforma_consulta_estatus=%s, plataforma_consulta_fecha=NOW() WHERE id=%s",
            (telefono or None, cuenta or None, estatus, r['id'])
        )
        cur2.close()
        resultados.append({"id": r['id'], "telefono": telefono, "cuenta": cuenta, "estatus": estatus})

    db.commit()
    db.close()
    return {"resultados": resultados}


@app.delete("/reportes-servicio/{reporte_id}")
def delete_reporte_servicio(reporte_id: int):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    imeis_to_revert = set()
    try:
        # Intentar leer con columnas nuevas; si falla, fallback a columnas básicas
        try:
            cursor.execute(
                "SELECT imei, sim_serie, imeis_articulos, sim_series FROM reportes_servicio WHERE id=%s",
                (reporte_id,)
            )
        except Exception:
            cursor.execute(
                "SELECT imei, sim_serie FROM reportes_servicio WHERE id=%s",
                (reporte_id,)
            )
        rep = cursor.fetchone()

        def add_imei(val: str | None):
            v = (val or '').strip()
            if v:
                imeis_to_revert.add(v)

        if rep:
            add_imei(rep.get("imei"))
            add_imei(rep.get("sim_serie"))
            # imeis_articulos puede venir como JSON string
            ia = rep.get("imeis_articulos") if isinstance(rep, dict) else None
            if isinstance(ia, (str, bytes)):
                try:
                    ia = json.loads(ia)
                except Exception:
                    ia = None
            if isinstance(ia, list):
                for li in ia:
                    try:
                        for im in (li.get("imeis") or []):
                            add_imei(im)
                        # NUEVO: también considerar SIMs por línea
                        for s in (li.get("sims") or []):
                            add_imei(s)
                    except Exception:
                        continue
            # sim_series puede venir como JSON string
            ss = rep.get("sim_series") if isinstance(rep, dict) else None
            if isinstance(ss, (str, bytes)):
                try:
                    ss = json.loads(ss)
                except Exception:
                    ss = None
            if isinstance(ss, list):
                for s in ss:
                    add_imei(s)

        # Revertir IMEIs a Disponible
        if imeis_to_revert:
            cur2 = db.cursor()
            try:
                cur2.executemany(
                    "UPDATE imeis SET status='Disponible' WHERE imei=%s",
                    [(i,) for i in imeis_to_revert]
                )
            finally:
                cur2.close()

        # Eliminar el reporte
        cur3 = db.cursor()
        try:
            cur3.execute("DELETE FROM reportes_servicio WHERE id=%s", (reporte_id,))
        finally:
            cur3.close()

        db.commit()
    except Exception as e:
        db.rollback()
        cursor.close(); db.close()
        raise HTTPException(status_code=500, detail=f"Error al eliminar reporte: {str(e)}")
    # Sincronizar stock de artículos tras revertir IMEIs/SIM a Disponible
    try:
        sincronizar_stock_articulos()
    except Exception:
        pass
    cursor.close(); db.close()
    return {"message": "Reporte eliminado", "imeis_revertidos": len(imeis_to_revert)}

@app.delete("/imeis/{imei}")
def delete_imei(imei: str):
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute("DELETE FROM imeis WHERE imei=%s", (imei,))
    db.commit()
    cursor.close()
    db.close()
    return {"message": "IMEI eliminado"}

ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24 * 7  # 7 días

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

def verify_password(plain_password, hashed_password):
    return pwd_context.verify(plain_password, hashed_password)

def get_password_hash(password):
    return pwd_context.hash(password)

def authenticate_user(username, password):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT * FROM usuarios WHERE username=%s", (username,))
    user = cursor.fetchone()
    cursor.close()
    db.close()
    if not user or not verify_password(password, user["password"]):
        return None
    return user

def create_access_token(data: dict, expires_delta: timedelta = None):
    to_encode = data.copy()
    expire = datetime.utcnow() + (expires_delta or timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES))
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)

@app.post("/token")
def login_for_access_token(request: Request, form_data: OAuth2PasswordRequestForm = Depends()):
    user = authenticate_user(form_data.username, form_data.password)
    if not user:
        raise HTTPException(status_code=400, detail="Incorrect username or password")

    # ultima_sesion = último login real. Además se deja una fila append-only en
    # usuarios_login_log (IP + equipo): registro incuestionable de cada ingreso.
    ip = (request.headers.get("x-forwarded-for", "").split(",")[0].strip()
          or (request.client.host if request.client else None))
    ua = (request.headers.get("user-agent") or "")[:255]
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute("UPDATE usuarios SET ultima_sesion = NOW() WHERE id = %s", (user["id"],))
    cursor.execute(
        "INSERT INTO usuarios_login_log (user_id, username, ip, user_agent) VALUES (%s, %s, %s, %s)",
        (user["id"], user["username"], ip, ua),
    )
    db.commit()
    cursor.close()
    db.close()
    
    access_token = create_access_token(data={"sub": user["username"], "user_id": user["id"], "sv": user.get("session_version", 1)})
    # Obtener los datos del usuario para devolverlos junto con el token
    user_data = {
        "id": user["id"],
        "username": user["username"],
        "perfil": user["perfil"]
    }
    return {
        "access_token": access_token,
        "token_type": "bearer",
        "user": user_data
    }

@app.get("/usuarios/me")
def get_usuario_actual(request: Request, token: str = Depends(oauth2_scheme)):
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        username: str = payload.get("sub")
        user_id: int = payload.get("user_id")
        if username is None or user_id is None:
            raise HTTPException(status_code=401, detail="Token inválido")
    except JWTError:
        raise HTTPException(status_code=401, detail="Token inválido")
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT id, username, perfil FROM usuarios WHERE id=%s", (user_id,))
    user = cursor.fetchone()
    if not user:
        cursor.close()
        db.close()
        raise HTTPException(status_code=404, detail="Usuario no encontrado")
    
    # Heartbeat pasivo: marca actividad, no login (ultima_sesion es solo /token)
    cursor.execute("UPDATE usuarios SET ultimo_ping = NOW() WHERE id = %s", (user_id,))
    db.commit()
    cursor.close()
    db.close()
    return user

# ---------------------
# Tickets: endpoints básicos
# ---------------------

class TicketCreate(BaseModel):
    cliente: str | None = None
    telefono: str
    usuario_plataforma: str
    titulo: str
    descripcion: str
    prioridad: str
    tipo: str
    imeis: list[str]
    autor: str
    created_by_user_id: int | None = None

class TicketUpdate(BaseModel):
    titulo: str | None = None
    descripcion: str | None = None
    prioridad: str | None = None
    tipo: str | None = None
    estado: str | None = None
    imeis: list[str] | None = None

class TicketComment(BaseModel):
    comment: str
    usuario: str

@app.post("/tickets")
def create_ticket(ticket: TicketCreate):
    db = get_db_connection()
    cursor = db.cursor()
    try:
        imeis_json = json.dumps(ticket.imeis)
        cursor.execute(
            """
            INSERT INTO tickets (
              cliente, telefono, usuario_plataforma, titulo, descripcion, prioridad, tipo,
              imeis, autor, created_by_user_id, estado
            ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'nuevo')
            """,
            (
                ticket.cliente, ticket.telefono, ticket.usuario_plataforma, ticket.titulo,
                ticket.descripcion, ticket.prioridad, ticket.tipo, imeis_json,
                ticket.autor, ticket.created_by_user_id
            )
        )
        db.commit()
        new_id = cursor.lastrowid
    except mysql.connector.Error as e:
        db.rollback(); cursor.close(); db.close()
        raise HTTPException(status_code=500, detail=f"Error al crear ticket: {str(e)}")
    cursor.close(); db.close()
    return {"id": new_id}

@app.get("/tickets")
def list_tickets(estado: str | None = Query(None), reporteId: int | None = Query(None)):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    try:
        base = "SELECT * FROM tickets"
        where = []
        vals = []
        if estado:
            where.append("estado=%s"); vals.append(estado)
        sql = base + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id DESC"
        cursor.execute(sql, tuple(vals))
        rows = cursor.fetchall() or []
        for r in rows:
            try:
                if isinstance(r.get("imeis"), str):
                    r["imeis"] = json.loads(r["imeis"]) if r["imeis"] else []
            except Exception:
                r["imeis"] = []
    except mysql.connector.Error as e:
        cursor.close(); db.close()
        raise HTTPException(status_code=500, detail=f"Error al listar tickets: {str(e)}")
    cursor.close(); db.close()
    return rows

@app.get("/tickets/{ticket_id}")
def get_ticket(ticket_id: int):
    db = get_db_connection()
    cur = db.cursor(dictionary=True)
    try:
        cur.execute("SELECT * FROM tickets WHERE id=%s", (ticket_id,))
        row = cur.fetchone()
        if not row:
            cur.close(); db.close()
            raise HTTPException(status_code=404, detail="Ticket no encontrado")
        try:
            if isinstance(row.get("imeis"), str):
                row["imeis"] = json.loads(row["imeis"]) if row["imeis"] else []
        except Exception:
            row["imeis"] = []
        # Comentarios
        try:
            c2 = db.cursor(dictionary=True)
            c2.execute("SELECT id, text, usuario, created_at FROM ticket_comments WHERE ticket_id=%s ORDER BY id ASC", (ticket_id,))
            row["comentarios"] = c2.fetchall() or []
            c2.close()
        except Exception:
            row["comentarios"] = []
    except mysql.connector.Error as e:
        cur.close(); db.close()
        raise HTTPException(status_code=500, detail=f"Error al obtener ticket: {str(e)}")
    cur.close(); db.close()
    return row

@app.patch("/tickets/{ticket_id}")
def update_ticket(ticket_id: int, patch: TicketUpdate):
    db = get_db_connection()
    cursor = db.cursor()
    try:
        campos = []
        valores = []
        data = patch.model_dump(exclude_unset=True)
        for k, v in data.items():
            col = None
            if k == 'titulo': col = 'titulo'
            elif k == 'descripcion': col = 'descripcion'
            elif k == 'prioridad': col = 'prioridad'
            elif k == 'tipo': col = 'tipo'
            elif k == 'estado': col = 'estado'
            elif k == 'imeis':
                col = 'imeis'
                v = json.dumps(v) if v is not None else None
            # Add support for new fields
            elif k == 'cliente': col = 'cliente'
            elif k == 'telefono': col = 'telefono'
            elif k == 'usuario_plataforma': col = 'usuario_plataforma'
            elif k == 'autor': col = 'autor'
            elif k == 'created_by_user_id': col = 'created_by_user_id'
            if col:
                campos.append(f"{col}=%s")
                valores.append(v)
        if not campos:
            cursor.close(); db.close()
            raise HTTPException(status_code=400, detail="Sin campos para actualizar")
        valores.append(ticket_id)
        sql = f"UPDATE tickets SET {', '.join(campos)} WHERE id=%s"
        cursor.execute(sql, valores)
        db.commit()
    except mysql.connector.Error as e:
        db.rollback(); cursor.close(); db.close()
        raise HTTPException(status_code=500, detail=f"Error al actualizar ticket: {str(e)}")
    cursor.close(); db.close()
    return {"message": "Ticket actualizado"}

@app.post("/tickets/{ticket_id}/comments")
def add_ticket_comment(ticket_id: int, body: TicketComment):
    text = (body.comment or '').strip()
    usuario = (body.usuario or '').strip()
    if not text:
        raise HTTPException(status_code=400, detail="Comentario vacío")
    if not usuario:
        raise HTTPException(status_code=400, detail="Usuario vacío")
    db = get_db_connection()
    cur = db.cursor()
    try:
        cur.execute("INSERT INTO ticket_comments (ticket_id, text, usuario) VALUES (%s,%s,%s)", (ticket_id, text, usuario))
        db.commit()
    except mysql.connector.Error as e:
        db.rollback(); cur.close(); db.close()
        raise HTTPException(status_code=500, detail=f"Error al comentar: {str(e)}")
    cur.close(); db.close()
    return {"message": "Comentario agregado"}

@app.delete("/tickets/{ticket_id}")
def delete_ticket(ticket_id: int):
    db = get_db_connection()
    cur = db.cursor()
    try:
        # Primero borrar comentarios asociados
        cur.execute("DELETE FROM ticket_comments WHERE ticket_id=%s", (ticket_id,))
        # Luego el ticket
        cur.execute("DELETE FROM tickets WHERE id=%s", (ticket_id,))
        db.commit()
    except mysql.connector.Error as e:
        db.rollback(); cur.close(); db.close()
        raise HTTPException(status_code=500, detail=f"Error al eliminar ticket: {str(e)}")
    cur.close(); db.close()
    return {"message": "Ticket eliminado"}

@app.get("/reportes-servicio/{reporte_id}/context")
def get_reporte_context(reporte_id: int):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    base = None
    try:
        cursor.execute(
            """
            SELECT rs.id AS reporte_id, rs.folio AS folio_reporte, rs.fecha AS fecha_reporte,
                   vt.id AS asignacion_id, v.id AS venta_id, v.folio AS folio_venta,
                   v.cliente_id, cte.nombre AS cliente_nombre, cte.correo AS cliente_correo,
                   cot.id AS cotizacion_id, cot.status AS cotizacion_status,
                   cot.autorizada AS cotizacion_autorizada, cot.fecha_autorizacion
            FROM reportes_servicio rs
            JOIN venta_tecnico vt ON vt.id = rs.asignacion_id
            JOIN ventas v ON v.id = vt.venta_id
            LEFT JOIN clientes cte ON cte.id = v.cliente_id
            LEFT JOIN cotizaciones cot ON cot.venta_id = v.id
            WHERE rs.id = %s
            LIMIT 1
            """,
            (reporte_id,)
        )
        base = cursor.fetchone()
        if not base:
            cursor.close(); db.close()
            raise HTTPException(status_code=404, detail="Reporte no encontrado")
        # IMEIs desde reporte
        imeis_set = set()
        try:
            c2 = db.cursor(dictionary=True)
            c2.execute("SELECT imei, imeis_articulos FROM reportes_servicio WHERE id=%s", (reporte_id,))
            rep = c2.fetchone() or {}
            c2.close()
            if rep.get("imei"):
                s = (rep["imei"] or '').strip()
                if s:
                    imeis_set.add(s)
            ia = rep.get("imeis_articulos")
            if isinstance(ia, (str, bytes)):
                try: ia = json.loads(ia)
                except Exception: ia = None
            if isinstance(ia, list):
                for li in ia:
                    try:
                        for im in (li.get('imeis') or []):
                            v = (im or '').strip()
                            if v: imeis_set.add(v)
                    except Exception:
                        continue
        except Exception:
            pass
        # IMEIs desde detalle_venta
        try:
            venta_id = base.get('venta_id')
            if venta_id:
                c3 = db.cursor()
                c3.execute("SELECT imei FROM detalle_venta WHERE venta_id=%s AND imei IS NOT NULL AND imei<>''", (venta_id,))
                for (im,) in c3.fetchall() or []:
                    vv = (im or '').strip()
                    if vv: imeis_set.add(vv)
                c3.close()
        except Exception:
            pass
        # Filtrar números de 10-20 dígitos
        def is_valid_imei(s: str) -> bool:
            return s.isdigit() and (10 <= len(s) <= 20)
        imeis_list = [s for s in sorted(imeis_set) if is_valid_imei(s)]
        base['imeis_json'] = imeis_list
        base['imeis_concat'] = ','.join(imeis_list) if imeis_list else None
    except mysql.connector.Error as e:
        cursor.close(); db.close()
        raise HTTPException(status_code=500, detail=f"Error al obtener contexto: {str(e)}")
    cursor.close(); db.close()
    return base

@app.get("/ubicaciones/{ubicacion_id}/articulos-stock")
def get_articulos_stock_por_ubicacion(ubicacion_id: int):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("""
        SELECT a.*, COUNT(i.id) as stock
        FROM articulos a
        JOIN imeis i ON i.articulo_id = a.id
        WHERE i.ubicacion_id = %s AND i.status IN ('Disponible', 'Devuelto')
        GROUP BY a.id
    """, (ubicacion_id,))
    articulos = cursor.fetchall()
    cursor.close()
    db.close()
    return articulos

class EmailRequest(BaseModel):
    destinatario: str
    asunto: str
    cuerpo: str

@app.post("/enviar-cotizacion")
def enviar_cotizacion(req: EmailRequest):
    smtp_server = "smtpout.secureserver.net"
    smtp_port = 465
    smtp_user = "pepe@gpsubicacionapi.com"
    smtp_pass = ""

    msg = MIMEText(req.cuerpo)
    msg["Subject"] = req.asunto
    msg["From"] = smtp_user
    msg["To"] = req.destinatario

    try:
        with smtplib.SMTP_SSL(smtp_server, smtp_port) as server:
            server.login(smtp_user, smtp_pass)
            server.sendmail(smtp_user, [req.destinatario], msg.as_string())
        return {"success": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/cotizaciones/enviar")
def enviar_cotizacion_al_cliente(data: dict = Body(...)):
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute(
        "INSERT INTO cotizaciones_enviadas (cotizacion_id, cliente_id, fecha_envio, status, email_destino) VALUES (%s, %s, NOW(), %s, %s)",
        (
            data["cotizacion_id"],
            data["cliente_id"],
            data.get("status", "Sin aprobar"),
            data.get("email_destino", "")
        )
    )
    db.commit()
    cursor.close()
    db.close()
    return {"message": "Cotización enviada y registrada"}


@app.get("/imeis/{imei}")
def get_imei(imei: str):
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute("SELECT motivo_devolucion FROM imeis WHERE imei=%s", (imei,))
    row = cursor.fetchone()
    return {"motivo_devolucion": row[0] if row else ""}

def registrar_movimiento(usuario, evento, articulo_id, articulo_nombre, imei, ubicacion_origen, ubicacion_destino, motivo):
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute("""
        INSERT INTO movimientos_inventario
        (usuario, evento, articulo_id, articulo_nombre, imei, ubicacion_origen, ubicacion_destino, motivo)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
    """, (usuario, evento, articulo_id, articulo_nombre, imei, ubicacion_origen, ubicacion_destino, motivo))
    db.commit()
    cursor.close()
    db.close()

@app.get("/movimientos-inventario")
def get_movimientos_inventario():
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT * FROM movimientos_inventario ORDER BY fecha DESC")
    movimientos = cursor.fetchall()
    cursor.close()
    db.close()
    return movimientos

@app.put("/usuarios/{usuario_id}")
def update_usuario(usuario_id: int, usuario: dict, current=Depends(require_admin)):
    from passlib.context import CryptContext
    pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
    db = get_db_connection()
    cursor = db.cursor()
    campos = []
    valores = []
    if "username" in usuario:
        campos.append("username=%s")
        valores.append(usuario["username"])
    if "perfil" in usuario:
        campos.append("perfil=%s")
        valores.append(usuario["perfil"])
    if "password" in usuario and usuario["password"]:
        hashed_password = pwd_context.hash(usuario["password"])
        campos.append("password=%s")
        valores.append(hashed_password)
    if not campos:
        cursor.close()
        db.close()
        return {"message": "Nada que actualizar"}
    valores.append(usuario_id)
    sql = f"UPDATE usuarios SET {', '.join(campos)} WHERE id=%s"
    cursor.execute(sql, valores)
    db.commit()
    cursor.close()
    db.close()
    return {"message": "Usuario actualizado"}

@app.delete("/usuarios/{usuario_id}")
def delete_usuario(usuario_id: int, current=Depends(require_admin)):
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute("DELETE FROM usuarios WHERE id=%s", (usuario_id,))
    db.commit()
    cursor.close()
    db.close()
    return {"message": "Usuario eliminado"}

@app.get("/ventas/{venta_id}/asignacion")
def get_asignacion_venta(venta_id: int):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("""
        SELECT venta_id, tecnico_id, fecha_servicio, hora_servicio, direccion, cp, link_ubicacion, cliente_info, fecha_asignacion
        FROM venta_tecnico
        WHERE venta_id = %s
        ORDER BY fecha_asignacion DESC LIMIT 1
    """, (venta_id,))
    asignacion = cursor.fetchone()
    cursor.close()
    db.close()
    # Deserializar cliente_info si existe
    if asignacion and asignacion.get('cliente_info'):
        try:
            asignacion['cliente_info'] = json.loads(asignacion['cliente_info'])
        except Exception:
            asignacion['cliente_info'] = None
    return asignacion or {}

@app.post("/reportes-servicio/{reporte_id}/comprobante")
def subir_comprobante_reporte(reporte_id: int, archivo: UploadFile = File(...), request: Request = None):
    """Sube un comprobante de pago para un reporte de servicio.
    Guarda bajo uploads/servicios/<folio>/ y marca comprobante_estado='pendiente'.
    """
    # Validar reporte y obtener asignacion_id
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT id, asignacion_id, folio FROM reportes_servicio WHERE id=%s", (reporte_id,))
    rep = cursor.fetchone()
    if not rep:
        cursor.close()
        db.close()
        raise HTTPException(status_code=404, detail="Reporte no encontrado")

    # Usar el folio del reporte (que ahora es el mismo que el de la venta)
    folio = rep.get("folio")
    if not folio:
        # fallback
        folio = f"ReporteServicio-{reporte_id}"

    # Crear carpeta y guardar archivo
    import pathlib, shutil
    safe_folio = ''.join(c for c in folio if c.isalnum() or c in ('-', '_'))
    base_dir = os.path.join("uploads", "servicios", safe_folio)
    os.makedirs(base_dir, exist_ok=True)
    filename = archivo.filename or "comprobante"
    # sanitizar nombre
    filename = ''.join(c for c in filename if c.isalnum() or c in ('-', '_', '.', ' ')).strip()
    dest_path = os.path.join(base_dir, filename)
    with open(dest_path, "wb") as out:
        shutil.copyfileobj(archivo.file, out)

    # Guardar en DB ruta y estado pendiente
    rel_path = os.path.relpath(dest_path, start=".")  # relativo al proyecto
    cursor2 = db.cursor()
    try:
        cursor2.execute(
            "UPDATE reportes_servicio SET comprobante_path=%s, comprobante_estado=%s WHERE id=%s",
            (rel_path, "pendiente", reporte_id)
        )
        db.commit()
    finally:
        cursor2.close()
        cursor.close()
        db.close()

    file_url = build_public_url(rel_path, request)
    return {"message": "Comprobante subido", "comprobante_path": rel_path, "comprobante_url": file_url, "estado": "pendiente"}

@app.put("/reportes-servicio/{reporte_id}/aprobar-comprobante")
def aprobar_comprobante_reporte(reporte_id: int, current=Depends(get_current_user)):
    """Aprueba el comprobante de un reporte. Requiere rol Admin. Marca pagado=1."""
    # Obtener perfil del usuario
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT id, username, perfil FROM usuarios WHERE id=%s", (current["user_id"],))
    user = cursor.fetchone()
    if not user or user.get("perfil") != "Admin":
        cursor.close()
        db.close()
        raise HTTPException(status_code=403, detail="No autorizado")

    # Verificar que exista un comprobante cargado
    cursor.execute("SELECT comprobante_path, comprobante_estado FROM reportes_servicio WHERE id=%s", (reporte_id,))
    rep = cursor.fetchone()
    if not rep:
        cursor.close()
        db.close()
        raise HTTPException(status_code=404, detail="Reporte no encontrado")
    if not rep.get("comprobante_path"):
        cursor.close()
        db.close()
        raise HTTPException(status_code=400, detail="No hay comprobante para aprobar")

    # Aprobar
    cursor2 = db.cursor()
    try:
        cursor2.execute(
            "UPDATE reportes_servicio SET comprobante_estado=%s, aprobado_por=%s, aprobado_fecha=NOW(), pagado=1 WHERE id=%s",
            ("aprobado", user.get("username"), reporte_id)
        )
        db.commit()
    finally:
        cursor2.close()
        cursor.close()
        db.close()
    return {"message": "Comprobante aprobado y reporte marcado como pagado"}

@app.put("/reportes-servicio/{reporte_id}/marcar-garantia")
def marcar_garantia_reporte(reporte_id: int, current=Depends(get_current_user)):
    """Cierra un reporte de servicio como garantía (sin cobro). No crea nota
    ni factura — solo deja constancia de quién y cuándo lo cerró, para que
    deje de figurar como pendiente de comprobante."""
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT id, username, perfil FROM usuarios WHERE id=%s", (current["user_id"],))
    user = cursor.fetchone()
    if not user or user.get("perfil") != "Admin":
        cursor.close()
        db.close()
        raise HTTPException(status_code=403, detail="No autorizado")

    for _col_sql in (
        "ALTER TABLE reportes_servicio ADD COLUMN cierre_garantia_por VARCHAR(100) NULL",
        "ALTER TABLE reportes_servicio ADD COLUMN cierre_garantia_fecha DATETIME NULL",
    ):
        try:
            cursor.execute(_col_sql)
        except Exception:
            pass

    cursor.execute("SELECT id, total FROM reportes_servicio WHERE id=%s", (reporte_id,))
    rep = cursor.fetchone()
    if not rep:
        cursor.close()
        db.close()
        raise HTTPException(status_code=404, detail="Reporte no encontrado")
    if float(rep.get("total") or 0) != 0:
        cursor.close()
        db.close()
        raise HTTPException(status_code=400, detail="Solo se puede marcar como garantía un reporte con total en $0")

    cursor2 = db.cursor()
    try:
        cursor2.execute(
            "UPDATE reportes_servicio SET cierre_garantia_por=%s, cierre_garantia_fecha=NOW() WHERE id=%s",
            (user.get("username"), reporte_id)
        )
        db.commit()
    finally:
        cursor2.close()
        cursor.close()
        db.close()
    return {"message": "Reporte cerrado como garantía", "cierre_garantia_por": user.get("username")}


@app.delete("/reportes-servicio/{reporte_id}/marcar-garantia")
def quitar_garantia_reporte(reporte_id: int, current=Depends(get_current_user)):
    """Deshace el cierre por garantía — el reporte vuelve a contar como pendiente."""
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT id, username, perfil FROM usuarios WHERE id=%s", (current["user_id"],))
    user = cursor.fetchone()
    if not user or user.get("perfil") != "Admin":
        cursor.close()
        db.close()
        raise HTTPException(status_code=403, detail="No autorizado")

    cursor.execute("SELECT id FROM reportes_servicio WHERE id=%s", (reporte_id,))
    if not cursor.fetchone():
        cursor.close()
        db.close()
        raise HTTPException(status_code=404, detail="Reporte no encontrado")

    cursor2 = db.cursor()
    try:
        cursor2.execute(
            "UPDATE reportes_servicio SET cierre_garantia_por=NULL, cierre_garantia_fecha=NULL WHERE id=%s",
            (reporte_id,)
        )
        db.commit()
    finally:
        cursor2.close()
        cursor.close()
        db.close()
    return {"message": "Garantía quitada, el reporte vuelve a contar como pendiente"}


def _marcar_pago_flag(reporte_id: int, pref: str, username: str):
    """pref: 'pagado_pasado' | 'pago_tecnico' — columnas <pref>_por / <pref>_fecha.
    Marca el reporte como ya pagado: no pide nota ni comprobante y deja de
    figurar como pendiente en Comisiones."""
    db = get_db_connection()
    cursor = db.cursor()
    for _col_sql in (
        f"ALTER TABLE reportes_servicio ADD COLUMN {pref}_por VARCHAR(100) NULL",
        f"ALTER TABLE reportes_servicio ADD COLUMN {pref}_fecha DATETIME NULL",
    ):
        try:
            cursor.execute(_col_sql)
        except Exception:
            pass
    try:
        cursor.execute("SELECT id FROM reportes_servicio WHERE id=%s", (reporte_id,))
        if not cursor.fetchone():
            raise HTTPException(status_code=404, detail="Reporte no encontrado")
        cursor.execute(
            f"UPDATE reportes_servicio SET {pref}_por=%s, {pref}_fecha=NOW() WHERE id=%s",
            (username, reporte_id)
        )
        db.commit()
    finally:
        cursor.close()
        db.close()


def _quitar_pago_flag(reporte_id: int, pref: str):
    db = get_db_connection()
    cursor = db.cursor()
    try:
        cursor.execute(
            f"UPDATE reportes_servicio SET {pref}_por=NULL, {pref}_fecha=NULL WHERE id=%s",
            (reporte_id,)
        )
        db.commit()
    finally:
        cursor.close()
        db.close()


@app.put("/reportes-servicio/{reporte_id}/pagado-pasado")
def marcar_pagado_pasado(reporte_id: int, current=Depends(require_admin)):
    _marcar_pago_flag(reporte_id, "pagado_pasado", current["username"])
    return {"message": "Reporte marcado como P/Pasado"}


@app.delete("/reportes-servicio/{reporte_id}/pagado-pasado")
def quitar_pagado_pasado(reporte_id: int, current=Depends(require_admin)):
    _quitar_pago_flag(reporte_id, "pagado_pasado")
    return {"message": "Marca quitada, el reporte vuelve a contar como pendiente"}


@app.put("/reportes-servicio/{reporte_id}/pago-tecnico")
def marcar_pago_tecnico(reporte_id: int, current=Depends(require_admin)):
    _marcar_pago_flag(reporte_id, "pago_tecnico", current["username"])
    return {"message": "Reporte marcado como P/Técnico"}


@app.delete("/reportes-servicio/{reporte_id}/pago-tecnico")
def quitar_pago_tecnico(reporte_id: int, current=Depends(require_admin)):
    _quitar_pago_flag(reporte_id, "pago_tecnico")
    return {"message": "Marca quitada, el reporte vuelve a contar como pendiente"}


@app.put("/reportes-servicio/{reporte_id}/rechazar-comprobante")
def rechazar_comprobante_reporte(reporte_id: int, current=Depends(get_current_user)):
    """Rechaza el comprobante de un reporte. Requiere rol Admin."""
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT id, username, perfil FROM usuarios WHERE id=%s", (current["user_id"],))
    user = cursor.fetchone()
    if not user or user.get("perfil") != "Admin":
        cursor.close()
        db.close()
        raise HTTPException(status_code=403, detail="No autorizado")

    cursor2 = db.cursor()
    try:
        cursor2.execute(
            "UPDATE reportes_servicio SET comprobante_estado=%s WHERE id=%s",
            ("rechazado", reporte_id)
        )
        db.commit()
    finally:
        cursor2.close()
        cursor.close()
        db.close()
    return {"message": "Comprobante rechazado"}

@app.post("/ventas/{venta_id}/constancia")
async def subir_constancia_fiscal(venta_id: int, archivo: UploadFile = File(...), rfc: str = Form(None), request: Request = None):
    ALLOWED_EXT = {'.pdf', '.png', '.jpg', '.jpeg'}
    MAX_SIZE_MB = 8
    import shutil

    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT id, folio FROM ventas WHERE id=%s", (venta_id,))
    venta_row = cursor.fetchone()
    if not venta_row:
        cursor.close(); db.close()
        raise HTTPException(status_code=404, detail="Venta no encontrada")

    folio = venta_row.get("folio") or f"VENTA-{venta_id}"
    safe_folio = ''.join(c for c in folio if c.isalnum() or c in ('-', '_'))

    filename = archivo.filename or 'constancia'
    filename = ''.join(c for c in filename if c.isalnum() or c in ('-', '_', '.', ' ')).strip()
    ext = os.path.splitext(filename)[1].lower()
    if ext not in ALLOWED_EXT:
        cursor.close(); db.close()
        raise HTTPException(status_code=400, detail=f"Extensión no permitida {ext}")

    data = await archivo.read()
    size_mb = len(data)/(1024*1024)
    if size_mb > MAX_SIZE_MB:
        cursor.close(); db.close()
        raise HTTPException(status_code=400, detail=f"Archivo supera {MAX_SIZE_MB}MB")

    base_dir = os.path.join('uploads', 'constancias', safe_folio)
    os.makedirs(base_dir, exist_ok=True)

    base_name, ext2 = os.path.splitext(filename)
    final_name = filename
    idx = 1
    while os.path.exists(os.path.join(base_dir, final_name)):
        final_name = f"{base_name}_{idx}{ext2}"; idx += 1

    dest_path = os.path.join(base_dir, final_name)
    with open(dest_path, 'wb') as f:
        f.write(data)

    rel_path = os.path.relpath(dest_path, start='.')

    cursor2 = db.cursor()
    try:
        try:
            cursor2.execute("ALTER TABLE ventas ADD COLUMN constancia_path VARCHAR(255) NULL")
        except Exception:
            pass
        try:
            cursor2.execute("ALTER TABLE ventas ADD COLUMN rfc VARCHAR(20) NULL")
        except Exception:
            pass
        cursor2.execute("UPDATE ventas SET constancia_path=%s, rfc=COALESCE(%s, rfc) WHERE id=%s", (rel_path, rfc, venta_id))
        db.commit()
    finally:
        cursor2.close(); cursor.close(); db.close()

    file_url = build_public_url(rel_path, request)
    return {"message": "Constancia subida", "constancia_path": rel_path, "constancia_url": file_url, "rfc": rfc}

@app.post("/clientes/{cliente_id}/constancia")
async def subir_constancia_fiscal_cliente(cliente_id: int, archivo: UploadFile = File(...), rfc: str = Form(None), request: Request = None):
    ALLOWED_EXT = {'.pdf', '.png', '.jpg', '.jpeg'}
    MAX_SIZE_MB = 8

    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT id, nombre FROM clientes WHERE id=%s", (cliente_id,))
    cliente_row = cursor.fetchone()
    if not cliente_row:
        cursor.close(); db.close()
        raise HTTPException(status_code=404, detail="Cliente no encontrado")

    nombre = cliente_row.get("nombre") or f"CLIENTE-{cliente_id}"
    safe_nombre = ''.join(c for c in nombre if c.isalnum() or c in ('-', '_'))

    filename = archivo.filename or 'constancia'
    filename = ''.join(c for c in filename if c.isalnum() or c in ('-', '_', '.', ' ')).strip()
    ext = os.path.splitext(filename)[1].lower()
    if ext not in ALLOWED_EXT:
        cursor.close(); db.close()
        raise HTTPException(status_code=400, detail=f"Extensión no permitida {ext}")

    data = await archivo.read()
    size_mb = len(data)/(1024*1024)
    if size_mb > MAX_SIZE_MB:
        cursor.close(); db.close()
        raise HTTPException(status_code=400, detail=f"Archivo supera {MAX_SIZE_MB}MB")

    base_dir = os.path.join('uploads', 'constancias_clientes', safe_nombre)
    os.makedirs(base_dir, exist_ok=True)

    base_name, ext2 = os.path.splitext(filename)
    final_name = filename
    idx = 1
    while os.path.exists(os.path.join(base_dir, final_name)):
        final_name = f"{base_name}_{idx}{ext2}"; idx += 1

    dest_path = os.path.join(base_dir, final_name)
    with open(dest_path, 'wb') as f:
        f.write(data)

    rel_path = os.path.relpath(dest_path, start='.')

    cursor2 = db.cursor()
    try:
        cursor2.execute("UPDATE clientes SET constancia_path=%s, rfc=COALESCE(%s, rfc) WHERE id=%s", (rel_path, rfc, cliente_id))
        db.commit()
    finally:
        cursor2.close(); cursor.close(); db.close()

    file_url = build_public_url(rel_path, request)
    return {"message": "Constancia fiscal subida exitosamente", "file_url": file_url}

@app.post("/extract-rfc")
async def extract_rfc_from_pdf(archivo: UploadFile = File(...)):
    import PyPDF2
    import re

    if archivo.content_type != 'application/pdf':
        raise HTTPException(status_code=400, detail="Solo archivos PDF")

    data = await archivo.read()
    pdf_reader = PyPDF2.PdfReader(io.BytesIO(data))
    text = ""
    for page in pdf_reader.pages:
        text += page.extract_text()

    # Buscar RFC: patrón de 12-13 caracteres alfanuméricos, empezando con letras
    rfc_pattern = re.search(r'\b[A-Z]{4}\d{6}[A-Z0-9]{3}\b', text)
    if rfc_pattern:
        rfc = rfc_pattern.group(0)
        return {"rfc": rfc}
    else:
        raise HTTPException(status_code=400, detail="RFC no encontrado en el PDF")


# =====================================================
# ACTIVACIONES RECIENTES - Endpoints
# =====================================================

class ActivacionReciente(BaseModel):
    cuenta: str
    numero_dispositivo: str
    nombre_dispositivo: str = ""
    modelo_dispositivo: str = ""
    numero_tarjeta_sim: str = ""
    hora_activacion: Optional[str] = None
    plataforma: str = ""

class BulkActivacionesRequest(BaseModel):
    activaciones: List[ActivacionReciente]
    cargado_por: str = "sistema"

@app.get("/activaciones-recientes")
def get_activaciones_recientes(
    status: Optional[str] = Query(None, description="Filtrar por status: pendiente, con_reporte, sin_reporte"),
    dias: Optional[int] = Query(30, description="Filtrar por días de antigüedad (ignorado si se manda anio+mes)"),
    anio: Optional[int] = Query(None, description="Año del filtro por mes calendario"),
    mes: Optional[int] = Query(None, ge=1, le=12, description="Mes del filtro (1-12), calendario completo"),
    cuenta: Optional[str] = Query(None, description="Filtrar por cuenta"),
    limit: Optional[int] = Query(500, description="Límite de registros")
):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    
    # Construir query con filtros
    query = """
        SELECT 
            ar.id,
            ar.cuenta,
            ar.numero_dispositivo,
            ar.nombre_dispositivo,
            ar.modelo_dispositivo,
            ar.numero_tarjeta_sim,
            ar.hora_activacion,
            ar.plataforma,
            ar.status,
            ar.reporte_servicio_id,
            ar.fecha_carga,
            rs.folio AS folio_reporte,
            rs.tipo_servicio,
            rs.nombre_instalador AS tecnico
        FROM activaciones_recientes ar
        LEFT JOIN reportes_servicio rs ON ar.reporte_servicio_id = rs.id
        WHERE 1=1
    """
    params = []
    
    if status:
        query += " AND ar.status = %s"
        params.append(status)
    
    if anio and mes:
        inicio_mes = datetime(anio, mes, 1)
        fin_mes = datetime(anio + 1, 1, 1) if mes == 12 else datetime(anio, mes + 1, 1)
        query += """ AND (
            (ar.hora_activacion >= %s AND ar.hora_activacion < %s)
            OR (ar.hora_activacion IS NULL AND ar.fecha_carga >= %s AND ar.fecha_carga < %s)
        )"""
        params.extend([inicio_mes, fin_mes, inicio_mes, fin_mes])
    elif dias:
        # Incluir registros con hora_activacion en rango O con hora_activacion NULL pero fecha_carga en rango
        query += """ AND (
            ar.hora_activacion >= DATE_SUB(NOW(), INTERVAL %s DAY)
            OR (ar.hora_activacion IS NULL AND ar.fecha_carga >= DATE_SUB(NOW(), INTERVAL %s DAY))
        )"""
        params.append(dias)
        params.append(dias)

    if cuenta:
        query += " AND ar.cuenta LIKE %s"
        params.append(f"%{cuenta}%")

    query += " ORDER BY ar.hora_activacion DESC"
    
    if limit:
        query += " LIMIT %s"
        params.append(limit)
    
    cursor.execute(query, params)
    activaciones = cursor.fetchall()
    
    # Convertir datetime a string
    for a in activaciones:
        if a.get('hora_activacion'):
            a['hora_activacion'] = a['hora_activacion'].isoformat() if hasattr(a['hora_activacion'], 'isoformat') else str(a['hora_activacion'])
        if a.get('fecha_carga'):
            a['fecha_carga'] = a['fecha_carga'].isoformat() if hasattr(a['fecha_carga'], 'isoformat') else str(a['fecha_carga'])
    
    cursor.close()
    db.close()
    
    return {
        "total": len(activaciones),
        "activaciones": activaciones
    }

@app.post("/activaciones-recientes/bulk")
def bulk_upsert_activaciones(data: BulkActivacionesRequest):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    
    insertados = 0
    actualizados = 0
    errores = []
    
    for activacion in data.activaciones:
        try:
            # Parsear fecha si viene como string
            hora_activacion = None
            if activacion.hora_activacion:
                try:
                    # Intentar varios formatos
                    for fmt in ['%Y-%m-%dT%H:%M:%S', '%Y-%m-%d %H:%M:%S', '%d/%m/%Y %H:%M:%S', '%Y-%m-%dT%H:%M:%S.%fZ']:
                        try:
                            hora_activacion = datetime.strptime(activacion.hora_activacion.replace('Z', ''), fmt.replace('Z', ''))
                            break
                        except:
                            continue
                    if not hora_activacion:
                        hora_activacion = datetime.fromisoformat(activacion.hora_activacion.replace('Z', '+00:00').replace('+00:00', ''))
                except:
                    hora_activacion = None
            
            # UPSERT: INSERT ... ON DUPLICATE KEY UPDATE
            cursor.execute("""
                INSERT INTO activaciones_recientes (
                    cuenta, numero_dispositivo, nombre_dispositivo, 
                    modelo_dispositivo, numero_tarjeta_sim, hora_activacion,
                    plataforma, cargado_por, status
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'pendiente')
                ON DUPLICATE KEY UPDATE
                    nombre_dispositivo = VALUES(nombre_dispositivo),
                    modelo_dispositivo = VALUES(modelo_dispositivo),
                    numero_tarjeta_sim = VALUES(numero_tarjeta_sim),
                    hora_activacion = VALUES(hora_activacion),
                    plataforma = VALUES(plataforma),
                    fecha_actualizacion = CURRENT_TIMESTAMP
            """, (
                activacion.cuenta,
                activacion.numero_dispositivo,
                activacion.nombre_dispositivo,
                activacion.modelo_dispositivo,
                activacion.numero_tarjeta_sim,
                hora_activacion,
                activacion.plataforma,
                data.cargado_por
            ))
            
            if cursor.rowcount == 1:
                insertados += 1
            elif cursor.rowcount == 2:  # MySQL devuelve 2 en UPDATE
                actualizados += 1
                
        except mysql.connector.Error as e:
            errores.append({
                "dispositivo": activacion.numero_dispositivo,
                "error": str(e)
            })
    
    db.commit()
    
    # Después de insertar, actualizar status basado en reportes existentes
    try:
        cursor.execute("""
            UPDATE activaciones_recientes ar
            INNER JOIN reportes_servicio rs ON ar.numero_dispositivo = rs.imei
            SET ar.status = 'con_reporte', ar.reporte_servicio_id = rs.id
            WHERE ar.status = 'pendiente'
        """)
        
        # Marcar como sin_reporte los que no tienen reporte
        cursor.execute("""
            UPDATE activaciones_recientes
            SET status = 'sin_reporte'
            WHERE status = 'pendiente'
            AND reporte_servicio_id IS NULL
        """)
        
        db.commit()
    except Exception as e:
        print(f"Error actualizando status: {e}")
    
    cursor.close()
    db.close()
    
    return {
        "message": "Carga completada",
        "insertados": insertados,
        "actualizados": actualizados,
        "errores": errores,
        "total_procesados": len(data.activaciones)
    }

@app.get("/activaciones-recientes/verificar-reportes")
def verificar_reportes_activaciones():
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    
    # Actualizar status basándose en reportes existentes
    # Buscar por IMEI en el campo imei de reportes_servicio
    cursor.execute("""
        UPDATE activaciones_recientes ar
        INNER JOIN reportes_servicio rs ON ar.numero_dispositivo = rs.imei
        SET ar.status = 'con_reporte', ar.reporte_servicio_id = rs.id
        WHERE ar.reporte_servicio_id IS NULL
    """)
    actualizados_imei = cursor.rowcount
    
    # También buscar en imeis_articulos (JSON array)
    cursor.execute("""
        SELECT ar.id, ar.numero_dispositivo, rs.id as reporte_id
        FROM activaciones_recientes ar
        CROSS JOIN reportes_servicio rs
        WHERE ar.reporte_servicio_id IS NULL
        AND rs.imeis_articulos IS NOT NULL
        AND JSON_SEARCH(rs.imeis_articulos, 'all', ar.numero_dispositivo) IS NOT NULL
    """)
    matches_json = cursor.fetchall()
    
    for match in matches_json:
        cursor.execute("""
            UPDATE activaciones_recientes 
            SET status = 'con_reporte', reporte_servicio_id = %s
            WHERE id = %s
        """, (match['reporte_id'], match['id']))
    
    actualizados_json = len(matches_json)
    
    # Marcar como sin_reporte los que no tienen reporte
    cursor.execute("""
        UPDATE activaciones_recientes
        SET status = 'sin_reporte'
        WHERE status = 'pendiente'
        AND reporte_servicio_id IS NULL
    """)
    sin_reporte = cursor.rowcount
    
    db.commit()
    
    # Obtener conteos
    cursor.execute("SELECT status, COUNT(*) as cantidad FROM activaciones_recientes GROUP BY status")
    conteos = {row['status']: row['cantidad'] for row in cursor.fetchall()}
    
    cursor.close()
    db.close()
    
    return {
        "message": "Verificación completada",
        "actualizados_por_imei": actualizados_imei,
        "actualizados_por_json": actualizados_json,
        "marcados_sin_reporte": sin_reporte,
        "conteos": conteos
    }

@app.put("/activaciones-recientes/por-dispositivo/status")
def update_activacion_status_por_dispositivo(data: dict = Body(...)):
    """Actualiza el status de una activación por cuenta y número de dispositivo (IMEI)"""
    db = get_db_connection()
    cursor = db.cursor()
    
    cuenta = data.get('cuenta', '').strip() if data.get('cuenta') else ''
    numero_dispositivo = data.get('numero_dispositivo', '').strip() if data.get('numero_dispositivo') else ''
    status = data.get('status')
    
    if not numero_dispositivo:
        raise HTTPException(status_code=400, detail="Número de dispositivo requerido")
    
    if status not in ['pendiente', 'con_reporte', 'sin_reporte', 'es_envio', 'no_requiere', 'desconocido', 'no_encontrado']:
        raise HTTPException(status_code=400, detail="Status inválido")
    
    # Actualizar por IMEI (y opcionalmente cuenta)
    if cuenta:
        cursor.execute("""
            UPDATE activaciones_recientes 
            SET status = %s
            WHERE cuenta = %s AND numero_dispositivo = %s
        """, (status, cuenta, numero_dispositivo))
    else:
        cursor.execute("""
            UPDATE activaciones_recientes 
            SET status = %s
            WHERE numero_dispositivo = %s
        """, (status, numero_dispositivo))
    
    db.commit()
    affected = cursor.rowcount
    cursor.close()
    db.close()
    
    return {"message": "Status actualizado", "actualizados": affected, "status": status}

@app.put("/activaciones-recientes/{activacion_id}/status")
def update_activacion_status(activacion_id: int, data: dict = Body(...)):
    db = get_db_connection()
    cursor = db.cursor()
    
    status = data.get('status')
    reporte_id = data.get('reporte_servicio_id')
    
    if status not in ['pendiente', 'con_reporte', 'sin_reporte', 'es_envio', 'no_requiere', 'desconocido', 'no_encontrado']:
        raise HTTPException(status_code=400, detail="Status inválido")
    
    cursor.execute("""
        UPDATE activaciones_recientes 
        SET status = %s, reporte_servicio_id = %s
        WHERE id = %s
    """, (status, reporte_id, activacion_id))
    
    db.commit()
    affected = cursor.rowcount
    cursor.close()
    db.close()
    
    if affected == 0:
        raise HTTPException(status_code=404, detail="Activación no encontrada")
    
    return {"message": "Status actualizado", "id": activacion_id, "status": status}

@app.get("/activaciones-recientes/por-imei/{imei}")
def buscar_activacion_por_imei(imei: str):
    """Busca una activación por su IMEI (número de dispositivo)"""
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    
    imei_limpio = imei.strip()
    
    if not imei_limpio:
        raise HTTPException(status_code=400, detail="IMEI requerido")
    
    cursor.execute("""
        SELECT ar.*, rs.folio as folio_reporte
        FROM activaciones_recientes ar
        LEFT JOIN reportes_servicio rs ON ar.reporte_servicio_id = rs.id
        WHERE ar.numero_dispositivo = %s
        ORDER BY ar.hora_activacion DESC
        LIMIT 1
    """, (imei_limpio,))
    
    activacion = cursor.fetchone()
    cursor.close()
    db.close()
    
    if not activacion:
        raise HTTPException(status_code=404, detail="Activación no encontrada")
    
    # Convertir fechas a string
    for key in ['hora_activacion', 'fecha_carga', 'fecha_actualizacion']:
        if activacion.get(key) and hasattr(activacion[key], 'isoformat'):
            activacion[key] = activacion[key].isoformat()
    
    return activacion

@app.put("/activaciones-recientes/por-imei/sin-reporte")
def marcar_sin_reporte_por_imei(data: dict = Body(...)):
    """Marca una activación como sin_reporte usando solo el IMEI"""
    db = get_db_connection()
    cursor = db.cursor()
    
    imei = data.get('imei', '').strip()
    
    if not imei:
        raise HTTPException(status_code=400, detail="IMEI requerido")
    
    cursor.execute("""
        UPDATE activaciones_recientes 
        SET status = 'sin_reporte', reporte_servicio_id = NULL
        WHERE numero_dispositivo = %s
    """, (imei,))
    
    db.commit()
    affected = cursor.rowcount
    cursor.close()
    db.close()
    
    return {"message": "Activación marcada como sin reporte", "imei": imei, "actualizados": affected}

@app.delete("/activaciones-recientes")
def delete_activaciones_antiguas(dias_antiguedad: int = Query(90, description="Eliminar registros más antiguos que X días")):
    db = get_db_connection()
    cursor = db.cursor()
    
    cursor.execute("""
        DELETE FROM activaciones_recientes 
        WHERE fecha_carga < DATE_SUB(NOW(), INTERVAL %s DAY)
    """, (dias_antiguedad,))
    
    eliminados = cursor.rowcount
    db.commit()
    cursor.close()
    db.close()
    
    return {"message": f"Limpieza completada", "eliminados": eliminados}

@app.get("/activaciones-recientes/stats")
def get_activaciones_stats():
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    
    # Conteo por status
    cursor.execute("""
        SELECT status, COUNT(*) as cantidad 
        FROM activaciones_recientes 
        GROUP BY status
    """)
    por_status = {row['status']: row['cantidad'] for row in cursor.fetchall()}
    
    # Conteo por modelo
    cursor.execute("""
        SELECT modelo_dispositivo, COUNT(*) as cantidad 
        FROM activaciones_recientes 
        GROUP BY modelo_dispositivo 
        ORDER BY cantidad DESC 
        LIMIT 10
    """)
    por_modelo = cursor.fetchall()
    
    # Activaciones últimos 7 días
    cursor.execute("""
        SELECT DATE(hora_activacion) as fecha, COUNT(*) as cantidad 
        FROM activaciones_recientes 
        WHERE hora_activacion >= DATE_SUB(NOW(), INTERVAL 7 DAY)
        GROUP BY DATE(hora_activacion) 
        ORDER BY fecha DESC
    """)
    ultimos_7_dias = cursor.fetchall()
    for row in ultimos_7_dias:
        if row.get('fecha'):
            row['fecha'] = row['fecha'].isoformat() if hasattr(row['fecha'], 'isoformat') else str(row['fecha'])
    
    cursor.close()
    db.close()
    
    return {
        "por_status": por_status,
        "por_modelo": por_modelo,
        "ultimos_7_dias": ultimos_7_dias,
        "total": sum(por_status.values()) if por_status else 0
    }


# =====================================================
# ENDPOINTS: RENOVACIONES RECIENTES
# =====================================================

@app.get("/renovaciones-recientes")
def get_renovaciones_recientes(
    status: str = Query(None, description="Filtrar por status"),
    dias: int = Query(30, description="Días de antigüedad (ignorado si se manda anio+mes)"),
    anio: Optional[int] = Query(None, description="Año del filtro por mes calendario"),
    mes: Optional[int] = Query(None, ge=1, le=12, description="Mes del filtro (1-12), calendario completo"),
    cuenta: str = Query(None, description="Filtrar por cuenta"),
    limit: int = Query(1000, description="Límite de registros")
):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)

    if anio and mes:
        inicio_mes = datetime(anio, mes, 1)
        fin_mes = datetime(anio + 1, 1, 1) if mes == 12 else datetime(anio, mes + 1, 1)
        query = """
            SELECT rr.*, rs.folio as folio_reporte
            FROM renovaciones_recientes rr
            LEFT JOIN reportes_servicio rs ON rr.reporte_servicio_id = rs.id
            WHERE (
                (rr.hora_activacion >= %s AND rr.hora_activacion < %s)
                OR (rr.hora_activacion IS NULL AND rr.fecha_carga >= %s AND rr.fecha_carga < %s)
            )
        """
        params = [inicio_mes, fin_mes, inicio_mes, fin_mes]
    else:
        query = """
            SELECT rr.*, rs.folio as folio_reporte
            FROM renovaciones_recientes rr
            LEFT JOIN reportes_servicio rs ON rr.reporte_servicio_id = rs.id
            WHERE (rr.hora_activacion >= DATE_SUB(NOW(), INTERVAL %s DAY)
                   OR (rr.hora_activacion IS NULL AND rr.fecha_carga >= DATE_SUB(NOW(), INTERVAL %s DAY)))
        """
        params = [dias, dias]

    if status:
        query += " AND rr.status = %s"
        params.append(status)
    if cuenta:
        query += " AND rr.cuenta LIKE %s"
        params.append(f"%{cuenta}%")
    
    query += " ORDER BY rr.hora_activacion DESC LIMIT %s"
    params.append(limit)
    
    cursor.execute(query, params)
    renovaciones = cursor.fetchall()
    
    # Convertir fechas a string
    for r in renovaciones:
        for key in ['hora_activacion', 'fecha_carga', 'fecha_actualizacion', 'tiempo_vencimiento_plataforma', 'hora_vencimiento_usuario']:
            if r.get(key) and hasattr(r[key], 'isoformat'):
                r[key] = r[key].isoformat()
    
    cursor.close()
    db.close()
    
    return {"total": len(renovaciones), "renovaciones": renovaciones}

@app.post("/renovaciones-recientes/bulk")
def guardar_renovaciones_bulk(data: dict = Body(...)):
    db = get_db_connection()
    cursor = db.cursor()
    
    renovaciones = data.get('renovaciones', [])
    cargado_por = data.get('cargado_por', 'sistema')
    
    insertados = 0
    actualizados = 0
    errores = []
    
    for r in renovaciones:
        try:
            cuenta = str(r.get('cuenta', 'SIN_CUENTA')).strip()
            numero_dispositivo = str(r.get('numero_dispositivo', '')).strip()
            
            if not numero_dispositivo:
                continue
            
            # Si no tiene cuenta, usar valor por defecto
            if not cuenta:
                cuenta = 'SIN_CUENTA'
            
            # Parsear fecha de activación
            hora_activacion = None
            hora_raw = r.get('hora_activacion')
            if hora_raw and hora_raw != '-':
                try:
                    if isinstance(hora_raw, str):
                        hora_activacion = hora_raw if hora_raw not in ['', '-', 'null', 'None'] else None
                    elif isinstance(hora_raw, (int, float)):
                        from datetime import datetime, timedelta
                        excel_epoch = datetime(1899, 12, 30)
                        hora_activacion = (excel_epoch + timedelta(days=hora_raw)).strftime('%Y-%m-%d %H:%M:%S')
                except:
                    hora_activacion = None
            
            # Parsear fecha de renovación (nuevo campo)
            fecha_renovacion = None
            fecha_ren_raw = r.get('fecha_renovacion')
            if fecha_ren_raw and fecha_ren_raw != '-':
                try:
                    if isinstance(fecha_ren_raw, str):
                        fecha_renovacion = fecha_ren_raw if fecha_ren_raw not in ['', '-', 'null', 'None'] else None
                    elif isinstance(fecha_ren_raw, (int, float)):
                        from datetime import datetime, timedelta
                        excel_epoch = datetime(1899, 12, 30)
                        fecha_renovacion = (excel_epoch + timedelta(days=fecha_ren_raw)).strftime('%Y-%m-%d %H:%M:%S')
                except:
                    fecha_renovacion = None
            
            # Parsear fechas de vencimiento
            # Valores especiales que indican "de por vida" y no son fechas válidas
            VALORES_VIDA = ['vida', 'para toda la vida', 'lifetime', 'ilimitado', 'unlimited', 'permanente', '-']
            
            tiempo_venc_plat = None
            tiempo_venc_raw = r.get('tiempo_vencimiento_plataforma')
            if tiempo_venc_raw:
                try:
                    if isinstance(tiempo_venc_raw, str):
                        # Verificar si es un valor especial de "vida"
                        if tiempo_venc_raw.strip().lower() in VALORES_VIDA:
                            tiempo_venc_plat = None  # Guardar como NULL
                        elif len(tiempo_venc_raw) >= 10 and tiempo_venc_raw[4] == '-':
                            # Parece una fecha válida (YYYY-MM-DD...)
                            tiempo_venc_plat = tiempo_venc_raw[:10]
                        else:
                            tiempo_venc_plat = None  # No es fecha válida
                    elif isinstance(tiempo_venc_raw, (int, float)):
                        from datetime import datetime, timedelta
                        excel_epoch = datetime(1899, 12, 30)
                        tiempo_venc_plat = (excel_epoch + timedelta(days=tiempo_venc_raw)).strftime('%Y-%m-%d')
                except:
                    tiempo_venc_plat = None
            
            hora_venc_usuario = None
            hora_venc_raw = r.get('hora_vencimiento_usuario')
            if hora_venc_raw:
                try:
                    if isinstance(hora_venc_raw, str):
                        # Verificar si es un valor especial de "vida"
                        if hora_venc_raw.strip().lower() in VALORES_VIDA:
                            hora_venc_usuario = None  # Guardar como NULL
                        elif len(hora_venc_raw) >= 10 and hora_venc_raw[4] == '-':
                            hora_venc_usuario = hora_venc_raw[:10]
                        else:
                            hora_venc_usuario = None
                    elif isinstance(hora_venc_raw, (int, float)):
                        from datetime import datetime, timedelta
                        excel_epoch = datetime(1899, 12, 30)
                        hora_venc_usuario = (excel_epoch + timedelta(days=hora_venc_raw)).strftime('%Y-%m-%d')
                except:
                    hora_venc_usuario = None
            
            # Obtener status del registro
            status = str(r.get('status', 'pendiente')).strip()
            if status not in ['pendiente', 'con_reporte', 'sin_reporte', 'es_envio', 'no_requiere', 'desconocido', 'no_encontrado']:
                status = 'pendiente'
            
            # Si es Tracksolid, guardar tipo_de_servicio
            plataforma_reg = str(r.get('plataforma', 'IOP'))[:50]
            tipo_de_servicio = str(r.get('tipo_de_servicio', ''))[:100] if plataforma_reg.lower() == 'tracksolid' else None

            # "Importar(...)" es una instalación, no una renovación: va directo
            # a activaciones_recientes (ver /renovaciones-recientes/mover-importaciones).
            if tipo_de_servicio and tipo_de_servicio.strip().lower().startswith('import'):
                _mover_renovacion_a_activacion(cursor, {
                    'cuenta': cuenta,
                    'numero_dispositivo': numero_dispositivo,
                    'nombre_dispositivo': str(r.get('nombre_dispositivo', ''))[:255],
                    'modelo_dispositivo': str(r.get('modelo_dispositivo', ''))[:100],
                    'numero_tarjeta_sim': str(r.get('numero_tarjeta_sim', ''))[:100],
                    'hora_activacion': hora_activacion,
                    'plataforma': plataforma_reg,
                    'status': status,
                    'reporte_servicio_id': None,
                    'cargado_por': cargado_por,
                    'tipo_de_servicio': tipo_de_servicio,
                })
                insertados += 1
                continue

            if plataforma_reg.lower() == 'tracksolid':
                cursor.execute("""
                    INSERT INTO renovaciones_recientes 
                    (cuenta, numero_dispositivo, nombre_dispositivo, modelo_dispositivo, 
                     numero_tarjeta_sim, hora_activacion, plataforma, periodo_de_renovacion,
                     tiempo_vencimiento_plataforma, hora_vencimiento_usuario, cargado_por, status, tipo_de_servicio)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON DUPLICATE KEY UPDATE
                        nombre_dispositivo = VALUES(nombre_dispositivo),
                        modelo_dispositivo = VALUES(modelo_dispositivo),
                        numero_tarjeta_sim = VALUES(numero_tarjeta_sim),
                        hora_activacion = COALESCE(VALUES(hora_activacion), hora_activacion),
                        plataforma = VALUES(plataforma),
                        periodo_de_renovacion = VALUES(periodo_de_renovacion),
                        tiempo_vencimiento_plataforma = VALUES(tiempo_vencimiento_plataforma),
                        hora_vencimiento_usuario = VALUES(hora_vencimiento_usuario),
                        status = VALUES(status),
                        tipo_de_servicio = VALUES(tipo_de_servicio),
                        fecha_actualizacion = NOW()
                """, (
                    cuenta,
                    numero_dispositivo,
                    str(r.get('nombre_dispositivo', ''))[:255],
                    str(r.get('modelo_dispositivo', ''))[:100],
                    str(r.get('numero_tarjeta_sim', ''))[:100],
                    hora_activacion,
                    plataforma_reg,
                    str(r.get('periodo_de_renovacion', ''))[:50],
                    tiempo_venc_plat,
                    hora_venc_usuario,
                    cargado_por,
                    status,
                    tipo_de_servicio
                ))
            else:
                cursor.execute("""
                    INSERT INTO renovaciones_recientes 
                    (cuenta, numero_dispositivo, nombre_dispositivo, modelo_dispositivo, 
                     numero_tarjeta_sim, hora_activacion, plataforma, periodo_de_renovacion,
                     tiempo_vencimiento_plataforma, hora_vencimiento_usuario, cargado_por, status)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON DUPLICATE KEY UPDATE
                        nombre_dispositivo = VALUES(nombre_dispositivo),
                        modelo_dispositivo = VALUES(modelo_dispositivo),
                        numero_tarjeta_sim = VALUES(numero_tarjeta_sim),
                        hora_activacion = COALESCE(VALUES(hora_activacion), hora_activacion),
                        plataforma = VALUES(plataforma),
                        periodo_de_renovacion = VALUES(periodo_de_renovacion),
                        tiempo_vencimiento_plataforma = VALUES(tiempo_vencimiento_plataforma),
                        hora_vencimiento_usuario = VALUES(hora_vencimiento_usuario),
                        status = VALUES(status),
                        fecha_actualizacion = NOW()
                """, (
                    cuenta,
                    numero_dispositivo,
                    str(r.get('nombre_dispositivo', ''))[:255],
                    str(r.get('modelo_dispositivo', ''))[:100],
                    str(r.get('numero_tarjeta_sim', ''))[:100],
                    hora_activacion,
                    plataforma_reg,
                    str(r.get('periodo_de_renovacion', ''))[:50],
                    tiempo_venc_plat,
                    hora_venc_usuario,
                    cargado_por,
                    status
                ))
            
            if cursor.rowcount == 1:
                insertados += 1
            else:
                actualizados += 1
                
        except Exception as e:
            errores.append({"registro": r, "error": str(e)})
    
    db.commit()
    cursor.close()
    db.close()
    
    return {
        "insertados": insertados,
        "actualizados": actualizados,
        "errores": errores[:10]  # Limitar errores mostrados
    }

@app.on_event("startup")
def _activaciones_recientes_col_tipo_servicio():
    """activaciones_recientes recibe registros movidos desde renovaciones
    (tipo 'Importar...'); necesita la misma columna para no perder el dato."""
    db = get_db_connection()
    cursor = db.cursor()
    for ddl in (
        "ALTER TABLE activaciones_recientes ADD COLUMN tipo_de_servicio VARCHAR(100) NULL",
        "ALTER TABLE renovaciones_recientes ADD COLUMN tipo_de_servicio VARCHAR(100) NULL",
    ):
        try:
            cursor.execute(ddl)
        except Exception:
            pass
    db.commit()
    cursor.close()
    db.close()


# status válidos en activaciones_recientes (los extra de renovaciones se
# mapean a 'pendiente' al mover).
_ACTIVACION_STATUS_OK = {"pendiente", "con_reporte", "sin_reporte", "es_envio", "no_requiere"}


def _mover_renovacion_a_activacion(cursor, row: dict):
    status = row.get("status") if row.get("status") in _ACTIVACION_STATUS_OK else "pendiente"
    cursor.execute(
        """
        INSERT INTO activaciones_recientes
            (cuenta, numero_dispositivo, nombre_dispositivo, modelo_dispositivo,
             numero_tarjeta_sim, hora_activacion, plataforma, status,
             reporte_servicio_id, cargado_por, tipo_de_servicio)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE
            nombre_dispositivo = VALUES(nombre_dispositivo),
            modelo_dispositivo = VALUES(modelo_dispositivo),
            numero_tarjeta_sim = VALUES(numero_tarjeta_sim),
            hora_activacion = COALESCE(VALUES(hora_activacion), hora_activacion),
            plataforma = VALUES(plataforma),
            status = VALUES(status),
            reporte_servicio_id = VALUES(reporte_servicio_id),
            tipo_de_servicio = VALUES(tipo_de_servicio),
            fecha_actualizacion = NOW()
        """,
        (
            row.get("cuenta") or "SIN_CUENTA",
            row.get("numero_dispositivo"),
            row.get("nombre_dispositivo") or "",
            row.get("modelo_dispositivo") or "",
            row.get("numero_tarjeta_sim") or "",
            row.get("hora_activacion"),
            row.get("plataforma") or "IOP",
            status,
            row.get("reporte_servicio_id"),
            row.get("cargado_por"),
            row.get("tipo_de_servicio"),
        ),
    )


@app.post("/renovaciones-recientes/mover-importaciones")
def mover_importaciones_a_instalaciones():
    """Los registros de renovaciones cuyo tipo de servicio empieza con
    'Import' (ej. 'Importar(1 año)', 'Import(10 years)') corresponden a
    instalaciones: se mueven a activaciones_recientes y se borran de
    renovaciones."""
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute(
        "SELECT * FROM renovaciones_recientes WHERE TRIM(tipo_de_servicio) LIKE 'Import%'"
    )
    filas = cursor.fetchall()
    movidos = 0
    errores = []
    upd = db.cursor()
    for row in filas:
        try:
            _mover_renovacion_a_activacion(upd, row)
            upd.execute("DELETE FROM renovaciones_recientes WHERE id=%s", (row["id"],))
            movidos += 1
        except Exception as e:
            errores.append({"id": row.get("id"), "imei": row.get("numero_dispositivo"), "error": str(e)})
    db.commit()
    upd.close()
    cursor.close()
    db.close()
    return {"movidos": movidos, "encontrados": len(filas), "errores": errores[:10]}


@app.get("/renovaciones-recientes/verificar-reportes")
def verificar_reportes_renovaciones():
    """Verifica y actualiza el status de reportes para renovaciones"""
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    
    # Buscar renovaciones que tienen reporte por IMEI en el campo principal
    cursor.execute("""
        UPDATE renovaciones_recientes rr
        INNER JOIN reportes_servicio rs ON rr.numero_dispositivo = rs.imei
        SET rr.status = 'con_reporte', rr.reporte_servicio_id = rs.id
        WHERE rr.status != 'con_reporte'
    """)
    actualizados_imei = cursor.rowcount

    # Un reporte de servicio puede agrupar varios IMEIs bajo imeis_articulos
    # (ej. varias SIMs/IMEIs en un mismo folio) — el IMEI principal (rs.imei)
    # es solo uno de ellos, así que también hay que buscar ahí antes de
    # marcar la renovación como sin reporte.
    cursor.execute("""
        SELECT rr.id, rr.numero_dispositivo, rs.id as reporte_id
        FROM renovaciones_recientes rr
        CROSS JOIN reportes_servicio rs
        WHERE rr.status != 'con_reporte'
        AND rs.imeis_articulos IS NOT NULL
        AND JSON_SEARCH(rs.imeis_articulos, 'all', rr.numero_dispositivo) IS NOT NULL
    """)
    matches_json = cursor.fetchall()
    for match in matches_json:
        cursor.execute("""
            UPDATE renovaciones_recientes
            SET status = 'con_reporte', reporte_servicio_id = %s
            WHERE id = %s
        """, (match['reporte_id'], match['id']))
    actualizados_json = len(matches_json)

    # Marcar como sin_reporte los que no tienen reporte
    cursor.execute("""
        UPDATE renovaciones_recientes
        SET status = 'sin_reporte'
        WHERE status = 'pendiente'
        AND reporte_servicio_id IS NULL
        AND status NOT IN ('es_envio', 'no_requiere')
    """)
    sin_reporte = cursor.rowcount

    # Obtener conteos actualizados
    cursor.execute("""
        SELECT status, COUNT(*) as cantidad
        FROM renovaciones_recientes
        GROUP BY status
    """)
    conteos = {row['status']: row['cantidad'] for row in cursor.fetchall()}

    db.commit()
    cursor.close()
    db.close()

    return {
        "actualizados_por_imei": actualizados_imei,
        "actualizados_por_json": actualizados_json,
        "marcados_sin_reporte": sin_reporte,
        "conteos": conteos
    }

@app.put("/renovaciones-recientes/por-dispositivo/status")
def update_renovacion_status_por_dispositivo(data: dict = Body(...)):
    db = get_db_connection()
    cursor = db.cursor()
    
    cuenta = data.get('cuenta', '').strip()
    numero_dispositivo = data.get('numero_dispositivo', '').strip()
    status = data.get('status')
    
    if not numero_dispositivo:
        raise HTTPException(status_code=400, detail="Número de dispositivo requerido")
    
    if status not in ['pendiente', 'con_reporte', 'sin_reporte', 'es_envio', 'no_requiere', 'desconocido', 'no_encontrado']:
        raise HTTPException(status_code=400, detail="Status inválido")
    
    if cuenta:
        cursor.execute("""
            UPDATE renovaciones_recientes 
            SET status = %s
            WHERE cuenta = %s AND numero_dispositivo = %s
        """, (status, cuenta, numero_dispositivo))
    else:
        cursor.execute("""
            UPDATE renovaciones_recientes 
            SET status = %s
            WHERE numero_dispositivo = %s
        """, (status, numero_dispositivo))
    
    db.commit()
    affected = cursor.rowcount
    cursor.close()
    db.close()
    
    return {"message": "Status actualizado", "actualizados": affected}

@app.put("/renovaciones-recientes/{renovacion_id}/status")
def update_renovacion_status(renovacion_id: int, data: dict = Body(...)):
    db = get_db_connection()
    cursor = db.cursor()
    
    status = data.get('status')
    reporte_id = data.get('reporte_servicio_id')
    
    if status not in ['pendiente', 'con_reporte', 'sin_reporte', 'es_envio', 'no_requiere', 'desconocido', 'no_encontrado']:
        raise HTTPException(status_code=400, detail="Status inválido")
    
    cursor.execute("""
        UPDATE renovaciones_recientes 
        SET status = %s, reporte_servicio_id = %s
        WHERE id = %s
    """, (status, reporte_id, renovacion_id))
    
    db.commit()
    affected = cursor.rowcount
    cursor.close()
    db.close()
    
    if affected == 0:
        raise HTTPException(status_code=404, detail="Renovación no encontrada")
    
    return {"message": "Status actualizado", "id": renovacion_id, "status": status}

@app.put("/renovaciones-recientes/por-imei/sin-reporte")
def marcar_renovacion_sin_reporte_por_imei(data: dict = Body(...)):
    """Marca una renovación como sin_reporte usando solo el IMEI"""
    db = get_db_connection()
    cursor = db.cursor()
    
    imei = data.get('imei', '').strip()
    
    if not imei:
        raise HTTPException(status_code=400, detail="IMEI requerido")
    
    cursor.execute("""
        UPDATE renovaciones_recientes 
        SET status = 'sin_reporte', reporte_servicio_id = NULL
        WHERE numero_dispositivo = %s
    """, (imei,))
    
    db.commit()
    affected = cursor.rowcount
    cursor.close()
    db.close()
    
    return {"message": "Renovación marcada como sin reporte", "imei": imei, "actualizados": affected}

@app.delete("/renovaciones-recientes")
def delete_renovaciones_antiguas(dias_antiguedad: int = Query(90, description="Eliminar registros más antiguos que X días")):
    db = get_db_connection()
    cursor = db.cursor()
    
    cursor.execute("""
        DELETE FROM renovaciones_recientes 
        WHERE fecha_carga < DATE_SUB(NOW(), INTERVAL %s DAY)
    """, (dias_antiguedad,))
    
    eliminados = cursor.rowcount
    db.commit()
    cursor.close()
    db.close()
    
    return {"message": "Limpieza completada", "eliminados": eliminados}

@app.get("/renovaciones-recientes/stats")
def get_renovaciones_stats():
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    
    # Conteo por status
    cursor.execute("""
        SELECT status, COUNT(*) as cantidad 
        FROM renovaciones_recientes 
        GROUP BY status
    """)
    por_status = {row['status']: row['cantidad'] for row in cursor.fetchall()}
    
    # Conteo por periodo de renovación
    cursor.execute("""
        SELECT periodo_de_renovacion, COUNT(*) as cantidad 
        FROM renovaciones_recientes 
        GROUP BY periodo_de_renovacion 
        ORDER BY cantidad DESC
    """)
    por_periodo = cursor.fetchall()
    
    # Renovaciones últimos 7 días
    cursor.execute("""
        SELECT DATE(hora_activacion) as fecha, COUNT(*) as cantidad 
        FROM renovaciones_recientes 
        WHERE hora_activacion >= DATE_SUB(NOW(), INTERVAL 7 DAY)
        GROUP BY DATE(hora_activacion) 
        ORDER BY fecha DESC
    """)
    ultimos_7_dias = cursor.fetchall()
    for row in ultimos_7_dias:
        if row.get('fecha'):
            row['fecha'] = row['fecha'].isoformat() if hasattr(row['fecha'], 'isoformat') else str(row['fecha'])
    
    cursor.close()
    db.close()
    
    return {
        "por_status": por_status,
        "por_periodo": por_periodo,
        "ultimos_7_dias": ultimos_7_dias,
        "total": sum(por_status.values()) if por_status else 0
    }


@app.get("/operacion-imeis")
def get_operacion_imeis(
    anio: Optional[int] = Query(None, description="Año del filtro por mes calendario"),
    mes: Optional[int] = Query(None, ge=1, le=12, description="Mes del filtro (1-12), calendario completo"),
    imei: Optional[str] = Query(None, description="Filtrar por IMEI (coincidencia parcial)"),
    limit: Optional[int] = Query(500, description="Límite de registros")
):
    """
    Vista de operación por IMEI: une activaciones y renovaciones recientes con el
    estatus/bodega del IMEI en inventario y, si existe, el reporte de servicio
    generado — la base para saber qué pasó con cada dispositivo desde que se activó.
    """
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)

    query = """
        SELECT
            CONCAT(base.tipo, '-', base.id) AS row_id,
            base.tipo, base.cuenta, base.plataforma, base.imei,
            base.hora_activacion, base.fecha_carga, base.status,
            rs.id AS reporte_servicio_id,
            im.status AS estatus_imei,
            ub.nombre AS bodega,
            rs.folio AS folio_reporte,
            rs.fecha AS fecha_reporte,
            rs.pagado AS reporte_pagado,
            rs.comprobante_path AS reporte_comprobante_path,
            rs.vendedor AS vendedor_reporte,
            rs.nombre_instalador AS tecnico_reporte
        FROM (
            SELECT 'Activación' AS tipo, ar.id, ar.numero_dispositivo AS imei, ar.cuenta, ar.plataforma,
                   ar.hora_activacion, ar.fecha_carga, ar.status, ar.reporte_servicio_id
            FROM activaciones_recientes ar
            UNION ALL
            SELECT 'Renovación' AS tipo, rr.id, rr.numero_dispositivo AS imei, rr.cuenta, rr.plataforma,
                   rr.hora_activacion, rr.fecha_carga, rr.status, rr.reporte_servicio_id
            FROM renovaciones_recientes rr
        ) base
        LEFT JOIN imeis im ON im.imei = base.imei
        LEFT JOIN ubicaciones ub ON ub.id = im.ubicacion_id
        LEFT JOIN reportes_servicio rs ON rs.id = COALESCE(
            base.reporte_servicio_id,
            (SELECT rs2.id FROM reportes_servicio rs2 WHERE rs2.imei = base.imei ORDER BY rs2.fecha DESC, rs2.id DESC LIMIT 1)
        )
        WHERE 1=1
    """
    params = []

    if anio and mes:
        inicio_mes = datetime(anio, mes, 1)
        fin_mes = datetime(anio + 1, 1, 1) if mes == 12 else datetime(anio, mes + 1, 1)
        query += """ AND (
            (base.hora_activacion >= %s AND base.hora_activacion < %s)
            OR (base.hora_activacion IS NULL AND base.fecha_carga >= %s AND base.fecha_carga < %s)
        )"""
        params.extend([inicio_mes, fin_mes, inicio_mes, fin_mes])

    if imei:
        query += " AND base.imei LIKE %s"
        params.append(f"%{imei}%")

    query += " ORDER BY base.hora_activacion DESC"
    if limit:
        query += " LIMIT %s"
        params.append(limit)

    cursor.execute(query, params)
    filas = cursor.fetchall()

    for f in filas:
        for key in ('hora_activacion', 'fecha_carga', 'fecha_reporte'):
            if f.get(key) and hasattr(f[key], 'isoformat'):
                f[key] = f[key].isoformat()
        f['reporte_pagado'] = bool(f.get('reporte_pagado'))

    cursor.close()
    db.close()

    return {"total": len(filas), "filas": filas}

@app.post("/renovaciones-recientes/datos-reporte")
def get_datos_reporte_renovacion(data: dict = Body(...)):
    """
    Recibe: imei, plataforma, sim, tipo_servicio, total, forma_pago
    Devuelve: todos los datos necesarios para generar el reporte de renovación:
      - datos de renovaciones_recientes (BD interna)
      - datos en vivo del dispositivo desde la API de la plataforma (IOP o Tracksolid)
      - datos del cliente relacionado
    """
    imei_input = str(data.get("imei", "")).strip()
    plataforma_input = str(data.get("plataforma", "")).strip()
    sim_input = str(data.get("sim", "")).strip()
    tipo_servicio_input = str(data.get("tipo_servicio", "")).strip()
    total_input = data.get("total", 0)
    forma_pago_input = str(data.get("forma_pago", "")).strip()

    if not imei_input:
        raise HTTPException(status_code=400, detail="El campo 'imei' es requerido")

    db = get_db_connection()
    cursor = db.cursor(dictionary=True)

    # 1. Buscar renovación reciente por IMEI en BD interna
    if plataforma_input:
        cursor.execute("""
            SELECT * FROM renovaciones_recientes
            WHERE numero_dispositivo = %s AND plataforma = %s
            ORDER BY hora_activacion DESC
            LIMIT 1
        """, (imei_input, plataforma_input))
    else:
        cursor.execute("""
            SELECT * FROM renovaciones_recientes
            WHERE numero_dispositivo = %s
            ORDER BY hora_activacion DESC
            LIMIT 1
        """, (imei_input,))
    renovacion = cursor.fetchone()

    # Convertir fechas a string
    if renovacion:
        for key in ['hora_activacion', 'fecha_carga', 'fecha_actualizacion',
                    'tiempo_vencimiento_plataforma', 'hora_vencimiento_usuario']:
            if renovacion.get(key) and hasattr(renovacion[key], 'isoformat'):
                renovacion[key] = renovacion[key].isoformat()

    cuenta = renovacion["cuenta"] if renovacion else ""
    nombre_dispositivo = renovacion["nombre_dispositivo"] if renovacion else ""
    modelo_dispositivo = renovacion["modelo_dispositivo"] if renovacion else ""
    sim_renovacion = renovacion["numero_tarjeta_sim"] if renovacion else ""
    periodo_renovacion = renovacion["periodo_de_renovacion"] if renovacion else ""
    vencimiento_plataforma = renovacion.get("tiempo_vencimiento_plataforma") if renovacion else None
    plataforma_final = renovacion["plataforma"] if renovacion else plataforma_input

    sim_final = sim_input if sim_input else sim_renovacion

    # 2. Buscar cliente por cuenta de plataforma
    cliente_id = None
    nombre_cliente = "NA"
    telefono_cliente = ""
    correo_cliente = ""
    direccion_cliente = ""

    if cuenta:
        cursor.execute("""
            SELECT c.id, c.nombre, c.correo, c.direccion
            FROM clientes c
            INNER JOIN usuarios_cliente uc ON uc.cliente_id = c.id
            WHERE LOWER(uc.usuario) = LOWER(%s)
            LIMIT 1
        """, (cuenta,))
        cliente_row = cursor.fetchone()
        if cliente_row:
            cliente_id = cliente_row["id"]
            nombre_cliente = cliente_row["nombre"]
            correo_cliente = cliente_row["correo"] or ""
            direccion_cliente = cliente_row["direccion"] or ""
            cursor.execute("SELECT telefono FROM telefonos_cliente WHERE cliente_id = %s LIMIT 1", (cliente_id,))
            tel_row = cursor.fetchone()
            telefono_cliente = tel_row["telefono"] if tel_row else ""

    cursor.close()
    db.close()

    # 3. Consultar la API de la plataforma en vivo por IMEI
    plataforma_data = None
    plataforma_error = None
    plat_lower = plataforma_final.lower().strip() if plataforma_final else plataforma_input.lower().strip()

    try:
        if plat_lower == "iop":
            if not os.getenv("IOPGPS_APPID"):
                plataforma_error = "Credenciales IOP no configuradas en .env"
            else:
                iop = _get_iop_client()
                resp = iop.get_device_detail(imei_input)
                if resp.get("code") == 0 and resp.get("data"):
                    raw = resp["data"]
                    # raw puede ser dict o list; normalizar a dict
                    if isinstance(raw, list) and raw:
                        raw = raw[0]
                    plataforma_data = raw
                    # Rellenar campos vacíos con datos de la plataforma si los tenemos
                    if not nombre_dispositivo:
                        nombre_dispositivo = raw.get("deviceName") or raw.get("name") or ""
                    if not modelo_dispositivo:
                        modelo_dispositivo = raw.get("model") or raw.get("deviceModel") or ""
                    if not cuenta:
                        cuenta = raw.get("account") or raw.get("accountId") or ""
                    if not sim_final:
                        sim_final = raw.get("sim") or raw.get("simNum") or ""
                else:
                    plataforma_error = resp.get("result") or resp.get("message") or "Sin datos"

        elif plat_lower in ("tracksolid", "tracksolidpro", "track"):
            if not os.getenv("TRACKSOLID_APP_KEY"):
                plataforma_error = "Credenciales Tracksolid no configuradas en .env"
            else:
                ts = _get_tracksolid_client()
                resp = ts.fetch_device_detail(imei_input)
                if resp.get("code") == 0 and resp.get("result"):
                    raw = resp["result"]
                    if isinstance(raw, list) and raw:
                        raw = raw[0]
                    plataforma_data = raw
                    if not nombre_dispositivo:
                        nombre_dispositivo = raw.get("deviceName") or raw.get("name") or ""
                    if not modelo_dispositivo:
                        modelo_dispositivo = raw.get("model") or raw.get("deviceModel") or ""
                    if not cuenta:
                        cuenta = raw.get("_account") or raw.get("account") or ""
                    if not sim_final:
                        sim_final = raw.get("sim") or raw.get("simNum") or ""
                    if not vencimiento_plataforma:
                        vencimiento_plataforma = raw.get("expireTime") or raw.get("serviceExpiredTime") or None
                else:
                    plataforma_error = resp.get("message") or f"code={resp.get('code')}"
        else:
            plataforma_error = f"Plataforma no reconocida: '{plataforma_final}'"

    except Exception as e:
        plataforma_error = str(e)

    return {
        # Datos que llegaron del frontend
        "imei": imei_input,
        "sim": sim_final,
        "plataforma": plataforma_final,
        "tipo_servicio": tipo_servicio_input,
        "total": total_input,
        "forma_pago": forma_pago_input,
        # Datos del dispositivo (combinados: BD interna + plataforma en vivo)
        "nombre_dispositivo": nombre_dispositivo,
        "modelo_dispositivo": modelo_dispositivo,
        "periodo_renovacion": periodo_renovacion,
        "vencimiento_plataforma": vencimiento_plataforma,
        "cuenta_plataforma": cuenta,
        # Datos del cliente
        "cliente_id": cliente_id,
        "nombre_cliente": nombre_cliente,
        "telefono_cliente": telefono_cliente,
        "correo_cliente": correo_cliente,
        "direccion_cliente": direccion_cliente,
        # Datos en vivo de la plataforma (respuesta RAW para uso adicional)
        "plataforma_live": plataforma_data,
        "plataforma_error": plataforma_error,
        # Registro completo de renovacion_reciente (BD interna)
        "renovacion_reciente": renovacion,
    }

# ═══════════════════════════════════════════════════════════════════════
# ══════════════ NOTAS DE PAGO ═════════════════════════════════════════
# ═══════════════════════════════════════════════════════════════════════

class NotaPagoCreate(BaseModel):
    ordenes: List[str]
    cliente: str
    total: float
    status: str = "pendiente de pago"
    reporte_ids: List[int] = []

@app.get("/notas-pago")
def get_notas_pago():
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    try:
        cursor.execute("ALTER TABLE reportes_servicio ADD COLUMN plataforma_cuenta VARCHAR(100) NULL")
    except Exception:
        pass
    cursor.execute("SELECT * FROM notas_pago ORDER BY id DESC")
    rows = cursor.fetchall()
    # Parsear ordenes JSON
    for r in rows:
        if isinstance(r.get('ordenes'), str):
            try:
                r['ordenes'] = json.loads(r['ordenes'])
            except Exception:
                r['ordenes'] = []
        if isinstance(r.get('reporte_ids'), str):
            try:
                r['reporte_ids'] = json.loads(r['reporte_ids'])
            except Exception:
                r['reporte_ids'] = []
        if r.get('fecha') and hasattr(r['fecha'], 'isoformat'):
            r['fecha'] = r['fecha'].isoformat()
        # Obtener IMEIs asociados desde reportes_servicio
        r['imeis'] = []
        rids = r.get('reporte_ids') or []
        if rids:
            placeholders = ','.join(['%s'] * len(rids))
            cursor.execute(f"SELECT imei, imeis_articulos FROM reportes_servicio WHERE id IN ({placeholders})", tuple(rids))
            reps = cursor.fetchall()
            imeis_set = []
            for rep in reps:
                if rep.get('imei'):
                    imeis_set.append(rep['imei'])
                ia = rep.get('imeis_articulos')
                if isinstance(ia, str):
                    try:
                        ia = json.loads(ia)
                    except Exception:
                        ia = []
                if isinstance(ia, list):
                    for item in ia:
                        for im in (item.get('imeis') or []):
                            if im:
                                imeis_set.append(im)
            r['imeis'] = imeis_set
        # Obtener instalador, vendedor, usuario y cuenta de plataforma desde reportes_servicio
        r['instalador'] = ''
        r['vendedor'] = ''
        r['usuario'] = ''
        r['cuenta'] = ''
        if rids:
            placeholders2 = ','.join(['%s'] * len(rids))
            cursor.execute(f"SELECT nombre_instalador, vendedor, usuario, plataforma_cuenta FROM reportes_servicio WHERE id IN ({placeholders2})", tuple(rids))
            reps2 = cursor.fetchall()
            instaladores = list({rep['nombre_instalador'] for rep in reps2 if rep.get('nombre_instalador')})
            vendedores_list = list({rep['vendedor'] for rep in reps2 if rep.get('vendedor')})
            usuarios_list = list({rep['usuario'] for rep in reps2 if rep.get('usuario')})
            # Si el reporte no trae plataforma_cuenta (no se consultó la
            # plataforma, o vino vacío en origen), cae al campo "usuario" del
            # reporte — es el mismo dato que el PDF del reporte de servicio
            # etiqueta como "Usuario", buena referencia de todos modos.
            cuentas_list = list({(rep.get('plataforma_cuenta') or rep.get('usuario')) for rep in reps2 if (rep.get('plataforma_cuenta') or rep.get('usuario'))})
            r['instalador'] = ', '.join(instaladores)
            r['vendedor'] = ', '.join(vendedores_list)
            r['usuario'] = ', '.join(usuarios_list)
            r['cuenta'] = ', '.join(cuentas_list)
        # Parsear comprobantes JSON (la lista completa vive en el detalle, aquí solo se
        # necesita saber si hay al menos uno para la reconciliación reportes-vs-comprobantes)
        if isinstance(r.get('comprobantes'), str):
            try:
                r['comprobantes'] = json.loads(r['comprobantes'])
            except Exception:
                r['comprobantes'] = []
        if r.get('comprobantes') is None:
            r['comprobantes'] = []
        # Comprobantes de pagos ligados (ingresos_banco ligados + pagos_nota):
        # el botón "Comprobante" del histórico también los expone, no solo los
        # subidos directo a la nota (ver Pagos.vue parseComprobantes).
        extra = []
        cursor.execute(
            "SELECT ib.comprobante_path AS p FROM ingreso_banco_notas ibn "
            "JOIN ingresos_banco ib ON ib.id = ibn.ingreso_id WHERE ibn.nota_id=%s",
            (r['id'],)
        )
        extra += [x['p'] for x in cursor.fetchall() if x.get('p')]
        cursor.execute("SELECT comprobante_path AS p FROM pagos_nota WHERE nota_id=%s", (r['id'],))
        extra += [x['p'] for x in cursor.fetchall() if x.get('p')]
        r['comprobantes_extra'] = extra
    cursor.close()
    db.close()
    return rows

@app.get("/pagos-asignaciones")
def get_pagos_asignaciones():
    """Mapa liviano reporte_id -> nota/factura para ConsultarReportes.vue.
    /notas-pago y /facturas-pago corren ~4 queries por fila (imeis, instalador,
    ingresos ligados, pagos) — con cientos de notas eso son miles de round-trips
    en el mount. Esta vista solo necesita id, reporte_ids y el estatus de pago."""
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT id, reporte_ids, status FROM notas_pago ORDER BY id DESC")
    notas = cursor.fetchall()
    cursor.execute("SELECT id, reporte_ids, pagado FROM facturas_pago ORDER BY id DESC")
    facturas = cursor.fetchall()
    cursor.close()
    db.close()

    def parse_ids(v):
        if isinstance(v, list):
            return v
        if isinstance(v, str):
            try:
                p = json.loads(v)
                return p if isinstance(p, list) else []
            except Exception:
                return []
        return []

    for n in notas:
        n["reporte_ids"] = parse_ids(n.get("reporte_ids"))
    for f in facturas:
        f["reporte_ids"] = parse_ids(f.get("reporte_ids"))
        f["pagado"] = bool(f.get("pagado"))
    return {"notas": notas, "facturas": facturas}

@app.get("/notas-pago/{nota_id}")
def get_nota_pago(nota_id: int):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT * FROM notas_pago WHERE id=%s", (nota_id,))
    row = cursor.fetchone()
    # Buscar detalle de órdenes (reportes asociados)
    detalle_ordenes = []
    if row:
        if isinstance(row.get('ordenes'), str):
            try:
                row['ordenes'] = json.loads(row['ordenes'])
            except Exception:
                row['ordenes'] = []
        reporte_ids = []
        if isinstance(row.get('reporte_ids'), str):
            try:
                reporte_ids = json.loads(row['reporte_ids'])
            except Exception:
                reporte_ids = []
        row['reporte_ids'] = reporte_ids
        if reporte_ids:
            placeholders = ','.join(['%s'] * len(reporte_ids))
            cursor.execute(
                f"SELECT id, folio, tipo_servicio, nombre_cliente, total, plataforma, usuario, imei, "
                f"sim_serie, monto_tecnico, imeis_articulos, sim_series FROM reportes_servicio WHERE id IN ({placeholders})",
                tuple(reporte_ids)
            )
            detalle_ordenes = cursor.fetchall()
            for d in detalle_ordenes:
                if d.get('total') is not None:
                    d['total'] = float(d['total'])
                if d.get('monto_tecnico') is not None:
                    d['monto_tecnico'] = float(d['monto_tecnico'])
                if isinstance(d.get('imeis_articulos'), str):
                    try:
                        d['imeis_articulos'] = json.loads(d['imeis_articulos']) if d['imeis_articulos'] else []
                    except Exception:
                        d['imeis_articulos'] = []
                if isinstance(d.get('sim_series'), str):
                    try:
                        d['sim_series'] = json.loads(d['sim_series']) if d['sim_series'] else []
                    except Exception:
                        d['sim_series'] = []
        row['detalle_ordenes'] = detalle_ordenes
        if row.get('fecha') and hasattr(row['fecha'], 'isoformat'):
            row['fecha'] = row['fecha'].isoformat()
        # Parsear comprobantes JSON
        if isinstance(row.get('comprobantes'), str):
            try:
                row['comprobantes'] = json.loads(row['comprobantes'])
            except Exception:
                row['comprobantes'] = []
        if row.get('comprobantes') is None:
            row['comprobantes'] = []
    cursor.close()
    db.close()
    if not row:
        raise HTTPException(status_code=404, detail="Nota no encontrada")
    return row

@app.post("/notas-pago")
def crear_nota_pago(data: NotaPagoCreate):
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute(
        """INSERT INTO notas_pago (ordenes, cliente, total, status, reporte_ids, fecha)
           VALUES (%s, %s, %s, %s, %s, NOW())""",
        (
            json.dumps(data.ordenes),
            data.cliente,
            data.total,
            data.status,
            json.dumps(data.reporte_ids)
        )
    )
    db.commit()
    new_id = cursor.lastrowid
    cursor.close()
    db.close()
    return {"message": "Nota creada exitosamente", "id": new_id}

@app.put("/notas-pago/{nota_id}/status")
def actualizar_status_nota(nota_id: int, data: dict = Body(...)):
    new_status = data.get('status', '').strip()
    if new_status not in ('pendiente de pago', 'pagado', 'cancelado'):
        raise HTTPException(status_code=400, detail="Status inválido. Valores: pendiente de pago, pagado, cancelado")
    db = get_db_connection()
    cursor = db.cursor()
    if new_status == 'cancelado':
        cursor.execute("UPDATE notas_pago SET status=%s, reporte_ids=%s WHERE id=%s", (new_status, json.dumps([]), nota_id))
    else:
        cursor.execute("UPDATE notas_pago SET status=%s WHERE id=%s", (new_status, nota_id))
    db.commit()
    affected = cursor.rowcount
    cursor.close()
    db.close()
    if affected == 0:
        raise HTTPException(status_code=404, detail="Nota no encontrada")
    return {"message": "Status actualizado", "id": nota_id, "status": new_status}

@app.put("/notas-pago/{nota_id}/lugar-pago")
def actualizar_lugar_pago_nota(nota_id: int, data: dict = Body(...)):
    lugar_pago = data.get('lugar_pago', '').strip()
    lugares_validos = ['ASP Vianey', 'ASP Renovaciones', 'Comercializadora', 'BBVA PAU', 'Mercadopago Victor', 'Mercadopago Eliseo', 'Efectivo oficina']
    if lugar_pago and lugar_pago not in lugares_validos:
        raise HTTPException(status_code=400, detail=f"Lugar de pago inválido. Valores: {', '.join(lugares_validos)}")
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute("UPDATE notas_pago SET lugar_pago=%s WHERE id=%s", (lugar_pago if lugar_pago else None, nota_id))
    db.commit()
    affected = cursor.rowcount
    cursor.close()
    db.close()
    if affected == 0:
        raise HTTPException(status_code=404, detail="Nota no encontrada")
    return {"message": "Lugar de pago actualizado", "id": nota_id, "lugar_pago": lugar_pago or None}

@app.put("/notas-pago/{nota_id}/editar-campos")
def editar_campos_nota(nota_id: int, data: dict = Body(...)):
    """Edición manual de cliente/total desde la tabla unificada de Comprobantes.
    El total normalmente se deriva de los reportes ligados (agregar/quitar-reportes),
    pero aquí se permite sobrescribirlo a mano igual que el resto de la fila."""
    campos = []
    valores = []
    if 'cliente' in data:
        campos.append("cliente=%s")
        valores.append(str(data.get('cliente') or '').strip())
    if 'total' in data:
        campos.append("total=%s")
        valores.append(float(data.get('total') or 0))
    if 'fecha' in data:
        campos.append("fecha=%s")
        valores.append(data.get('fecha') or None)
    if 'orden_manual' in data:
        campos.append("orden_manual=%s")
        valores.append(data.get('orden_manual'))
    if not campos:
        raise HTTPException(status_code=400, detail="Nada que actualizar")
    db = get_db_connection()
    cursor = db.cursor()
    try:
        cursor.execute("ALTER TABLE notas_pago ADD COLUMN orden_manual INT NULL")
    except Exception:
        pass
    cursor.execute("SELECT id FROM notas_pago WHERE id=%s", (nota_id,))
    if not cursor.fetchone():
        cursor.close()
        db.close()
        raise HTTPException(status_code=404, detail="Nota no encontrada")
    valores.append(nota_id)
    cursor.execute(f"UPDATE notas_pago SET {', '.join(campos)} WHERE id=%s", valores)
    db.commit()
    cursor.close()
    db.close()
    return {"message": "Campos actualizados", "id": nota_id}

_CODIGO_POR_ESTADO_VALIDACION = {'pendiente': 0, 'aprobado': 1, 'rechazado': 2}

@app.put("/notas-pago/{nota_id}/validado")
def validar_nota_pago(nota_id: int, data: dict = Body(...)):
    validado = _CODIGO_POR_ESTADO_VALIDACION.get(data.get('estado'), 1 if data.get('validado') else 0)
    db = get_db_connection()
    cursor = db.cursor()
    try:
        cursor.execute("ALTER TABLE notas_pago ADD COLUMN validado TINYINT(1) NOT NULL DEFAULT 0")
        db.commit()
    except Exception:
        pass
    cursor.execute("UPDATE notas_pago SET validado=%s WHERE id=%s", (validado, nota_id))
    db.commit()
    affected = cursor.rowcount
    cursor.close()
    db.close()
    if affected == 0:
        raise HTTPException(status_code=404, detail="Nota no encontrada")
    return {"message": "Validado actualizado", "id": nota_id, "validado": bool(validado)}

@app.put("/notas-pago/{nota_id}/observaciones")
def actualizar_observaciones_nota(nota_id: int, data: dict = Body(...)):
    observaciones = data.get('observaciones', '')
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute("UPDATE notas_pago SET observaciones=%s WHERE id=%s", (observaciones or None, nota_id))
    db.commit()
    affected = cursor.rowcount
    cursor.close()
    db.close()
    if affected == 0:
        raise HTTPException(status_code=404, detail="Nota no encontrada")
    return {"message": "Observaciones actualizadas", "id": nota_id}

@app.put("/notas-pago/{nota_id}/datos-pago")
def actualizar_datos_pago_nota(nota_id: int, data: dict = Body(...)):
    db = get_db_connection()
    cursor = db.cursor()
    for _col_sql in (
        "ALTER TABLE notas_pago ADD COLUMN metodo_pago VARCHAR(5) NULL",
        "ALTER TABLE notas_pago ADD COLUMN forma_pago VARCHAR(5) NULL",
        "ALTER TABLE notas_pago ADD COLUMN notas_extra TEXT NULL",
    ):
        try:
            cursor.execute(_col_sql)
        except Exception:
            pass
    cursor.execute(
        "UPDATE notas_pago SET metodo_pago=%s, forma_pago=%s, notas_extra=%s WHERE id=%s",
        (data.get('metodo_pago') or None, data.get('forma_pago') or None, data.get('notas_extra') or None, nota_id)
    )
    db.commit()
    affected = cursor.rowcount
    cursor.close()
    db.close()
    if affected == 0:
        raise HTTPException(status_code=404, detail="Nota no encontrada")
    return {"message": "Datos de pago actualizados", "id": nota_id}

@app.delete("/notas-pago/{nota_id}")
def eliminar_nota_pago(nota_id: int):
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute("SELECT COUNT(*) FROM pagos_nota WHERE nota_id=%s", (nota_id,))
    n_pagos = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM ingreso_banco_notas WHERE nota_id=%s", (nota_id,))
    n_ingresos = cursor.fetchone()[0]
    if n_pagos or n_ingresos:
        cursor.close(); db.close()
        partes = []
        if n_pagos:
            partes.append(f"{n_pagos} pago(s) directo(s)")
        if n_ingresos:
            partes.append(f"{n_ingresos} ingreso(s) bancario(s) ligado(s)")
        raise HTTPException(
            status_code=400,
            detail=f"Esta nota tiene {' y '.join(partes)}. Desvincúlalos antes de eliminar la nota."
        )
    cursor.execute("DELETE FROM notas_pago WHERE id=%s", (nota_id,))
    db.commit()
    affected = cursor.rowcount
    cursor.close()
    db.close()
    if affected == 0:
        raise HTTPException(status_code=404, detail="Nota no encontrada")
    return {"message": "Nota eliminada"}

@app.post("/notas-pago/{nota_id}/comprobante")
def subir_comprobante_nota(nota_id: int, archivo: UploadFile = File(...)):
    import shutil
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT id, comprobantes FROM notas_pago WHERE id=%s", (nota_id,))
    row = cursor.fetchone()
    if not row:
        cursor.close()
        db.close()
        raise HTTPException(status_code=404, detail="Nota no encontrada")
    # Parsear lista existente
    existentes = []
    if row.get('comprobantes'):
        try:
            existentes = json.loads(row['comprobantes']) if isinstance(row['comprobantes'], str) else row['comprobantes']
        except Exception:
            existentes = []
    base_dir = os.path.join("uploads", "pagos", "notas", str(nota_id))
    os.makedirs(base_dir, exist_ok=True)
    filename = archivo.filename or "comprobante"
    filename = ''.join(c for c in filename if c.isalnum() or c in ('-', '_', '.', ' ')).strip()
    # Evitar colisión de nombres
    dest_path = os.path.join(base_dir, filename)
    base_name, ext = os.path.splitext(filename)
    counter = 1
    while os.path.exists(dest_path):
        dest_path = os.path.join(base_dir, f"{base_name}_{counter}{ext}")
        counter += 1
    with open(dest_path, "wb") as out:
        shutil.copyfileobj(archivo.file, out)
    rel_path = dest_path.replace("\\", "/")
    existentes.append(rel_path)
    cursor2 = db.cursor()
    cursor2.execute("UPDATE notas_pago SET comprobantes=%s WHERE id=%s", (json.dumps(existentes), nota_id))
    db.commit()
    cursor2.close()
    cursor.close()
    db.close()
    return {"message": "Comprobante subido", "path": rel_path, "comprobantes": existentes}

@app.delete("/notas-pago/{nota_id}/comprobante")
def eliminar_comprobante_nota(nota_id: int, data: dict = Body(...)):
    path = data.get('path', '').strip()
    if not path:
        raise HTTPException(status_code=400, detail="Se requiere 'path' del comprobante a eliminar")
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT id, comprobantes FROM notas_pago WHERE id=%s", (nota_id,))
    row = cursor.fetchone()
    if not row:
        cursor.close()
        db.close()
        raise HTTPException(status_code=404, detail="Nota no encontrada")
    existentes = []
    if row.get('comprobantes'):
        try:
            existentes = json.loads(row['comprobantes']) if isinstance(row['comprobantes'], str) else row['comprobantes']
        except Exception:
            existentes = []
    if path not in existentes:
        cursor.close()
        db.close()
        raise HTTPException(status_code=404, detail="Comprobante no encontrado en la lista")
    existentes.remove(path)
    # Eliminar archivo físico
    if os.path.exists(path):
        os.remove(path)
    cursor2 = db.cursor()
    cursor2.execute("UPDATE notas_pago SET comprobantes=%s WHERE id=%s", (json.dumps(existentes), nota_id))
    db.commit()
    cursor2.close()
    cursor.close()
    db.close()
    return {"message": "Comprobante eliminado", "comprobantes": existentes}

@app.put("/notas-pago/{nota_id}/agregar-reportes")
def agregar_reportes_nota(nota_id: int, data: dict = Body(...)):
    nuevos_ids = data.get('reporte_ids', [])
    if not nuevos_ids:
        raise HTTPException(status_code=400, detail="Se requiere 'reporte_ids'")
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT id, reporte_ids, status FROM notas_pago WHERE id=%s", (nota_id,))
    nota = cursor.fetchone()
    if not nota:
        cursor.close(); db.close()
        raise HTTPException(status_code=404, detail="Nota no encontrada")
    if nota.get('status') == 'pagado':
        cursor.close(); db.close()
        raise HTTPException(status_code=400, detail="No se puede modificar una nota pagada")
    existing_ids = []
    if nota.get('reporte_ids'):
        try:
            existing_ids = json.loads(nota['reporte_ids']) if isinstance(nota['reporte_ids'], str) else nota['reporte_ids']
        except Exception:
            existing_ids = []
    combined_ids = list(dict.fromkeys(existing_ids + nuevos_ids))  # preservar orden, sin duplicados
    new_ordenes = []
    new_total = 0.0
    if combined_ids:
        placeholders = ','.join(['%s'] * len(combined_ids))
        cursor.execute(f"SELECT id, folio, total FROM reportes_servicio WHERE id IN ({placeholders})", tuple(combined_ids))
        reportes = cursor.fetchall()
        new_ordenes = [r['folio'] for r in reportes if r.get('folio')]
        new_total = sum(float(r['total'] or 0) for r in reportes)
    cursor2 = db.cursor()
    cursor2.execute(
        "UPDATE notas_pago SET reporte_ids=%s, ordenes=%s, total=%s WHERE id=%s",
        (json.dumps(combined_ids), json.dumps(new_ordenes), new_total, nota_id)
    )
    db.commit()
    cursor2.close(); cursor.close(); db.close()
    return {"message": "Reportes agregados", "id": nota_id, "reporte_ids": combined_ids}

@app.put("/notas-pago/{nota_id}/quitar-reportes")
def quitar_reportes_nota(nota_id: int, data: dict = Body(...)):
    ids_a_quitar = data.get('reporte_ids', [])
    if not ids_a_quitar:
        raise HTTPException(status_code=400, detail="Se requiere 'reporte_ids'")
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT id, reporte_ids, status FROM notas_pago WHERE id=%s", (nota_id,))
    nota = cursor.fetchone()
    if not nota:
        cursor.close(); db.close()
        raise HTTPException(status_code=404, detail="Nota no encontrada")
    if nota.get('status') == 'pagado':
        cursor.close(); db.close()
        raise HTTPException(status_code=400, detail="No se puede modificar una nota pagada")
    existing_ids = []
    if nota.get('reporte_ids'):
        try:
            existing_ids = json.loads(nota['reporte_ids']) if isinstance(nota['reporte_ids'], str) else nota['reporte_ids']
        except Exception:
            existing_ids = []
    quitar_set = set(ids_a_quitar)
    combined_ids = [rid for rid in existing_ids if rid not in quitar_set]
    new_ordenes = []
    new_total = 0.0
    if combined_ids:
        placeholders = ','.join(['%s'] * len(combined_ids))
        cursor.execute(f"SELECT id, folio, total FROM reportes_servicio WHERE id IN ({placeholders})", tuple(combined_ids))
        reportes = cursor.fetchall()
        new_ordenes = [r['folio'] for r in reportes if r.get('folio')]
        new_total = sum(float(r['total'] or 0) for r in reportes)
    cursor2 = db.cursor()
    cursor2.execute(
        "UPDATE notas_pago SET reporte_ids=%s, ordenes=%s, total=%s WHERE id=%s",
        (json.dumps(combined_ids), json.dumps(new_ordenes), new_total, nota_id)
    )
    db.commit()
    cursor2.close(); cursor.close(); db.close()
    return {"message": "Reportes quitados", "id": nota_id, "reporte_ids": combined_ids}


# ═══════════════════════════════════════════════════════════════════════
# ══════════════ FACTURAS DE PAGO ═════════════════════════════════════
# ═══════════════════════════════════════════════════════════════════════

class FacturaPagoCreate(BaseModel):
    ordenes: List[str]
    cliente: str
    cliente_id: Optional[int] = None
    total: float
    status: str = "Pendiente timbre"
    reporte_ids: List[int] = []
    productos_manual: Optional[List[dict]] = None
    pagado: bool = False

@app.get("/facturas-pago")
def get_facturas_pago():
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    try:
        cursor.execute("ALTER TABLE reportes_servicio ADD COLUMN plataforma_cuenta VARCHAR(100) NULL")
    except Exception:
        pass
    cursor.execute("SELECT * FROM facturas_pago ORDER BY id DESC")
    rows = cursor.fetchall()
    for r in rows:
        if isinstance(r.get('ordenes'), str):
            try:
                r['ordenes'] = json.loads(r['ordenes'])
            except Exception:
                r['ordenes'] = []
        if isinstance(r.get('reporte_ids'), str):
            try:
                r['reporte_ids'] = json.loads(r['reporte_ids'])
            except Exception:
                r['reporte_ids'] = []
        if isinstance(r.get('productos_manual'), str):
            try:
                r['productos_manual'] = json.loads(r['productos_manual'])
            except Exception:
                r['productos_manual'] = None
        r['pagado'] = bool(r.get('pagado'))
        if r.get('fecha') and hasattr(r['fecha'], 'isoformat'):
            r['fecha'] = r['fecha'].isoformat()
        # Obtener IMEIs asociados desde reportes_servicio
        r['imeis'] = []
        rids = r.get('reporte_ids') or []
        if rids:
            placeholders = ','.join(['%s'] * len(rids))
            cursor.execute(f"SELECT imei, imeis_articulos FROM reportes_servicio WHERE id IN ({placeholders})", tuple(rids))
            reps = cursor.fetchall()
            imeis_set = []
            for rep in reps:
                if rep.get('imei'):
                    imeis_set.append(rep['imei'])
                ia = rep.get('imeis_articulos')
                if isinstance(ia, str):
                    try:
                        ia = json.loads(ia)
                    except Exception:
                        ia = []
                if isinstance(ia, list):
                    for item in ia:
                        for im in (item.get('imeis') or []):
                            if im:
                                imeis_set.append(im)
            r['imeis'] = imeis_set
        # Obtener instalador, vendedor, usuario y cuenta de plataforma desde reportes_servicio
        r['instalador'] = ''
        r['vendedor'] = ''
        r['usuario'] = ''
        r['cuenta'] = ''
        if rids:
            placeholders2 = ','.join(['%s'] * len(rids))
            cursor.execute(f"SELECT nombre_instalador, vendedor, usuario, plataforma_cuenta FROM reportes_servicio WHERE id IN ({placeholders2})", tuple(rids))
            reps2 = cursor.fetchall()
            instaladores = list({rep['nombre_instalador'] for rep in reps2 if rep.get('nombre_instalador')})
            vendedores_list = list({rep['vendedor'] for rep in reps2 if rep.get('vendedor')})
            usuarios_list = list({rep['usuario'] for rep in reps2 if rep.get('usuario')})
            # Si el reporte no trae plataforma_cuenta (no se consultó la
            # plataforma, o vino vacío en origen), cae al campo "usuario" del
            # reporte — es el mismo dato que el PDF del reporte de servicio
            # etiqueta como "Usuario", buena referencia de todos modos.
            cuentas_list = list({(rep.get('plataforma_cuenta') or rep.get('usuario')) for rep in reps2 if (rep.get('plataforma_cuenta') or rep.get('usuario'))})
            r['instalador'] = ', '.join(instaladores)
            r['vendedor'] = ', '.join(vendedores_list)
            r['usuario'] = ', '.join(usuarios_list)
            r['cuenta'] = ', '.join(cuentas_list)
        if isinstance(r.get('comprobantes'), str):
            try:
                r['comprobantes'] = json.loads(r['comprobantes'])
            except Exception:
                r['comprobantes'] = []
        if r.get('comprobantes') is None:
            r['comprobantes'] = []
        # Comprobantes de ingresos bancarios ligados a la factura (conciliación),
        # igual que en el histórico de notas (ver Pagos.vue parseComprobantes).
        cursor.execute(
            "SELECT ib.comprobante_path AS p FROM ingreso_banco_notas ibn "
            "JOIN ingresos_banco ib ON ib.id = ibn.ingreso_id WHERE ibn.factura_id=%s",
            (r['id'],)
        )
        r['comprobantes_extra'] = [x['p'] for x in cursor.fetchall() if x.get('p')]

    # Saldo de complementos de pago (REP) para facturas PPD — así la lista
    # puede mostrar "Parcial: $X/$Y" en vez del simple pagado/pendiente que
    # no tiene sentido cuando el pago llega en varias parcialidades.
    ids_ppd = [r['id'] for r in rows if (r.get('metodo_pago') or '').upper() == 'PPD']
    if ids_ppd:
        placeholders = ','.join(['%s'] * len(ids_ppd))
        cursor.execute(
            f"SELECT factura_id, COALESCE(SUM(monto),0) AS pagado FROM pagos_ppd "
            f"WHERE factura_id IN ({placeholders}) AND status='Timbrado' GROUP BY factura_id",
            tuple(ids_ppd)
        )
        pagados_por_factura = {row['factura_id']: float(row['pagado']) for row in cursor.fetchall()}
        for r in rows:
            if (r.get('metodo_pago') or '').upper() == 'PPD':
                total_pagado = pagados_por_factura.get(r['id'], 0.0)
                r['pagos_ppd_total'] = total_pagado
                r['pagos_ppd_saldo'] = round(float(r.get('total') or 0) - total_pagado, 2)

    cursor.close()
    db.close()
    return rows

@app.get("/facturas-pago/{factura_id}")
def get_factura_pago(factura_id: int):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT * FROM facturas_pago WHERE id=%s", (factura_id,))
    row = cursor.fetchone()
    detalle_ordenes = []
    if row:
        if isinstance(row.get('ordenes'), str):
            try:
                row['ordenes'] = json.loads(row['ordenes'])
            except Exception:
                row['ordenes'] = []
        reporte_ids = []
        if isinstance(row.get('reporte_ids'), str):
            try:
                reporte_ids = json.loads(row['reporte_ids'])
            except Exception:
                reporte_ids = []
        row['reporte_ids'] = reporte_ids
        if isinstance(row.get('productos_manual'), str):
            try:
                row['productos_manual'] = json.loads(row['productos_manual'])
            except Exception:
                row['productos_manual'] = None
        row['pagado'] = bool(row.get('pagado'))
        if reporte_ids:
            placeholders = ','.join(['%s'] * len(reporte_ids))
            cursor.execute(
                f"SELECT id, folio, tipo_servicio, nombre_cliente, total, plataforma, usuario, imei, "
                f"sim_serie, monto_tecnico, imeis_articulos, sim_series FROM reportes_servicio WHERE id IN ({placeholders})",
                tuple(reporte_ids)
            )
            detalle_ordenes = cursor.fetchall()
            for d in detalle_ordenes:
                if d.get('total') is not None:
                    d['total'] = float(d['total'])
                if d.get('monto_tecnico') is not None:
                    d['monto_tecnico'] = float(d['monto_tecnico'])
                if isinstance(d.get('imeis_articulos'), str):
                    try:
                        d['imeis_articulos'] = json.loads(d['imeis_articulos']) if d['imeis_articulos'] else []
                    except Exception:
                        d['imeis_articulos'] = []
                if isinstance(d.get('sim_series'), str):
                    try:
                        d['sim_series'] = json.loads(d['sim_series']) if d['sim_series'] else []
                    except Exception:
                        d['sim_series'] = []
        row['detalle_ordenes'] = detalle_ordenes
        if row.get('fecha') and hasattr(row['fecha'], 'isoformat'):
            row['fecha'] = row['fecha'].isoformat()
        # Parsear comprobantes JSON
        if isinstance(row.get('comprobantes'), str):
            try:
                row['comprobantes'] = json.loads(row['comprobantes'])
            except Exception:
                row['comprobantes'] = []
        if row.get('comprobantes') is None:
            row['comprobantes'] = []
    cursor.close()
    db.close()
    if not row:
        raise HTTPException(status_code=404, detail="Factura no encontrada")
    return row

def _fusionar_comprobantes_de_reportes(factura_id: int, reporte_ids: list, comprobantes_actuales: list) -> list:
    """Copia (no mueve) el comprobante de cada reporte_servicio ligado hacia
    la carpeta de comprobantes de la factura y lo agrega a su lista —
    queda realmente disponible/editable ahí (se ve, se puede abrir/borrar,
    cuenta como comprobante de la factura), no solo referenciado. No marca
    la factura como pagada; eso sigue siendo criterio humano."""
    if not reporte_ids:
        return comprobantes_actuales

    db = _get_db()
    cursor = db.cursor(dictionary=True)
    placeholders = ','.join(['%s'] * len(reporte_ids))
    cursor.execute(
        f"SELECT id, folio, comprobante_path FROM reportes_servicio "
        f"WHERE id IN ({placeholders}) AND comprobante_path IS NOT NULL AND comprobante_path<>''",
        tuple(reporte_ids)
    )
    reps = cursor.fetchall()
    cursor.close()
    db.close()
    if not reps:
        return comprobantes_actuales

    import shutil
    nuevos = list(comprobantes_actuales)
    nombres_existentes = {os.path.basename(p) for p in nuevos}
    base_dir = os.path.join("uploads", "pagos", "facturas", str(factura_id))
    os.makedirs(base_dir, exist_ok=True)

    for rep in reps:
        origen = rep["comprobante_path"]
        if not origen or not os.path.exists(origen):
            continue
        folio_safe = ''.join(c for c in (rep.get("folio") or f"reporte_{rep['id']}") if c.isalnum() or c in ('-', '_'))
        origen_basename = os.path.basename(origen)
        nombre_destino = f"{folio_safe}_{origen_basename}"
        # Si este mismo archivo del reporte ya está en la factura — sea con el
        # nombre prefijado de siempre, o (facturas viejas) el nombre suelto de
        # cuando esta función todavía no prefijaba con el folio — no se copia
        # de nuevo. Sin este chequeo, correr "Sincronizar comprobantes" sobre
        # una factura vieja duplicaba el mismo comprobante bajo el nombre nuevo.
        ya_existe = nombre_destino in nombres_existentes or any(
            n == origen_basename or n.endswith(f"_{origen_basename}") for n in nombres_existentes
        )
        if ya_existe:
            continue
        destino = os.path.join(base_dir, nombre_destino)
        try:
            shutil.copyfile(origen, destino)
        except Exception:
            continue
        nuevos.append(destino.replace("\\", "/"))
        nombres_existentes.add(nombre_destino)

    return nuevos


@app.post("/facturas-pago")
def crear_factura_pago(data: FacturaPagoCreate):
    db = get_db_connection()
    cursor = db.cursor()
    try:
        cursor.execute("ALTER TABLE facturas_pago ADD COLUMN productos_manual TEXT NULL")
        db.commit()
    except Exception:
        pass
    try:
        cursor.execute("ALTER TABLE facturas_pago ADD COLUMN pagado TINYINT(1) NOT NULL DEFAULT 0")
        db.commit()
    except Exception:
        pass
    try:
        cursor.execute("ALTER TABLE facturas_pago ADD COLUMN cliente_id INT NULL")
        db.commit()
    except Exception:
        pass
    cursor.execute(
        """INSERT INTO facturas_pago (ordenes, cliente, cliente_id, total, status, reporte_ids, productos_manual, pagado, fecha)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW())""",
        (
            json.dumps(data.ordenes),
            data.cliente,
            data.cliente_id,
            data.total,
            data.status,
            json.dumps(data.reporte_ids),
            json.dumps(data.productos_manual) if data.productos_manual else None,
            int(data.pagado)
        )
    )
    db.commit()
    new_id = cursor.lastrowid

    if data.reporte_ids:
        comprobantes = _fusionar_comprobantes_de_reportes(new_id, data.reporte_ids, [])
        if comprobantes:
            cursor.execute("UPDATE facturas_pago SET comprobantes=%s WHERE id=%s", (json.dumps(comprobantes), new_id))
            db.commit()
    cursor.close()
    db.close()
    return {"message": "Prefactura creada exitosamente", "id": new_id}


def _identificadores_reporte(r: dict) -> list:
    """IMEIs/SIMs de un reporte_servicio, en el mismo orden en que se capturaron
    (imei/sim_serie primero, luego lo agrupado en imeis_articulos/sim_series),
    sin duplicados. Mismo criterio de extracción que ya usa eliminar_reporte_servicio."""
    vistos = set()
    identificadores = []

    def agregar(v):
        vv = (v or '').strip()
        if vv and vv not in vistos:
            vistos.add(vv)
            identificadores.append(vv)

    agregar(r.get('imei'))
    agregar(r.get('sim_serie'))

    ia = r.get('imeis_articulos')
    if isinstance(ia, (str, bytes)):
        try:
            ia = json.loads(ia)
        except Exception:
            ia = None
    if isinstance(ia, list):
        for li in ia:
            try:
                for im in (li.get('imeis') or []):
                    agregar(im)
                for s in (li.get('sims') or []):
                    agregar(s)
            except Exception:
                continue

    ss = r.get('sim_series')
    if isinstance(ss, (str, bytes)):
        try:
            ss = json.loads(ss)
        except Exception:
            ss = None
    if isinstance(ss, list):
        for s in ss:
            agregar(s)

    return identificadores


# Catálogo SAT c_ClaveUnidad — solo las que aparecen en /articulos de este
# negocio (ver codigoUnidadSat/unidadSat en la tabla articulos); cualquier
# otra clave cae al fallback genérico "Servicio".
UNIDADES_SAT_LABELS = {
    'H87': 'Pieza',
    'E48': 'Unidad de servicio',
    'pcs': 'Pieza',
}


def _articulos_catalogo() -> tuple:
    """Trae /articulos completo y lo indexa por id y por nombre (lower) —
    de ahí sale el codigoSat/unidadSat real de cada producto, en vez de
    adivinarlo por palabras clave del tipo_servicio."""
    db = _get_db()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT id, nombre, codigoSat, unidadSat, codigoUnidadSat FROM articulos")
    articulos = cursor.fetchall()
    cursor.close()
    db.close()
    por_id = {a['id']: a for a in articulos if a.get('id') is not None}
    por_nombre = {(a['nombre'] or '').strip().lower(): a for a in articulos if a.get('nombre')}
    return por_id, por_nombre


def _clave_unidad_desde_articulo(articulo: dict) -> tuple:
    clave = (articulo.get('codigoUnidadSat') or articulo.get('unidadSat') or 'E48').strip() or 'E48'
    return clave, UNIDADES_SAT_LABELS.get(clave, 'Servicio')


def _productos_desde_reporte(r: dict, articulos_por_id: dict, articulos_por_nombre: dict) -> list:
    """Arma los conceptos de factura de un reporte_servicio. Cada grupo de
    imeis_articulos trae su propio articulo_id (el artículo real que se
    vendió/instaló) — se usa para sacar el codigoSat/unidadSat verdadero del
    catálogo en vez de adivinarlo por palabras clave del tipo_servicio, que
    solo distinguía 'renovación/migración' de 'todo lo demás'. Si un grupo no
    trae articulo_id (servicio manual, reportes viejos) se intenta matchear
    su tipo_servicio contra el nombre del artículo; si tampoco hay match, cae
    al criterio anterior como último recurso.

    El precio por unidad se reparte parejo entre TODOS los identificadores
    del reporte (mismo criterio que antes) — reportes_servicio solo trae un
    total global, no un precio desglosado por artículo."""
    tipo_reporte = (r.get('tipo_servicio') or '').strip()
    total_base = round(float(r.get('total') or 0) / 1.16, 2)
    total_identificadores = len(_identificadores_reporte(r)) or 1
    valor_unitario = round(total_base / total_identificadores, 2)

    def clave_fallback(tipo: str) -> str:
        es_renovacion_o_migracion = 'renovacion' in tipo.lower() or 'migracion' in tipo.lower()
        return "81112501" if es_renovacion_o_migracion else "81112100"

    def resolver_articulo(articulo_id, tipo: str):
        if articulo_id and articulo_id in articulos_por_id:
            return articulos_por_id[articulo_id]
        return articulos_por_nombre.get(tipo.strip().lower())

    ia = r.get('imeis_articulos')
    if isinstance(ia, (str, bytes)):
        try:
            ia = json.loads(ia)
        except Exception:
            ia = None

    productos = []
    if isinstance(ia, list) and ia:
        for grupo in ia:
            tipo = (grupo.get('tipo_servicio') or tipo_reporte).strip()
            ids_grupo = [str(v).strip() for v in (grupo.get('imeis') or []) if str(v or '').strip()]
            ids_grupo += [str(v).strip() for v in (grupo.get('sims') or []) if str(v or '').strip()]
            cantidad = len(ids_grupo) or 1

            articulo = resolver_articulo(grupo.get('articulo_id'), tipo)
            if articulo and articulo.get('codigoSat'):
                clave_prod_serv = articulo['codigoSat']
                clave_unidad, unidad = _clave_unidad_desde_articulo(articulo)
            else:
                clave_prod_serv = clave_fallback(tipo)
                clave_unidad, unidad = "E48", "Servicio"

            descripcion = f"{tipo.upper()} - {' '.join(ids_grupo)}" if (tipo and ids_grupo) else (tipo or ' '.join(ids_grupo) or f"Servicio {r.get('folio') or r.get('id')}")

            productos.append(Producto(
                ClaveProdServ=clave_prod_serv,
                ClaveUnidad=clave_unidad,
                Unidad=unidad,
                Descripcion=descripcion,
                ValorUnitario=valor_unitario,
                Importe=round(valor_unitario * cantidad, 2),
                Cantidad=cantidad
            ))
        return productos

    # Reportes sin imeis_articulos (viejos, o servicio 100% manual): un solo
    # concepto con todos los identificadores sueltos, igual que antes.
    identificadores = _identificadores_reporte(r)
    articulo = articulos_por_nombre.get(tipo_reporte.strip().lower())
    if articulo and articulo.get('codigoSat'):
        clave_prod_serv = articulo['codigoSat']
        clave_unidad, unidad = _clave_unidad_desde_articulo(articulo)
    else:
        clave_prod_serv = clave_fallback(tipo_reporte)
        clave_unidad, unidad = "E48", "Servicio"

    if identificadores:
        cantidad = len(identificadores)
        descripcion = f"{tipo_reporte.upper()} - {' '.join(identificadores)}" if tipo_reporte else ' '.join(identificadores)
    else:
        cantidad = 1
        descripcion = tipo_reporte or f"Servicio {r.get('folio') or r.get('id')}"

    return [Producto(
        ClaveProdServ=clave_prod_serv,
        ClaveUnidad=clave_unidad,
        Unidad=unidad,
        Descripcion=descripcion,
        ValorUnitario=valor_unitario if identificadores else total_base,
        Importe=round((valor_unitario if identificadores else total_base) * cantidad, 2),
        Cantidad=cantidad
    )]


def _productos_de_factura(factura: dict) -> list:
    """Arma la lista de Producto de una factura_pago, ya sea desde sus
    reportes_servicio ligados o desde productos_manual — mismo criterio que
    usaba timbrar_factura_pago() inline, ahora compartido con
    generar_prefactura_factura_pago()."""
    reporte_ids = factura.get('reporte_ids')
    if isinstance(reporte_ids, str):
        try:
            reporte_ids = json.loads(reporte_ids)
        except Exception:
            reporte_ids = []
    reporte_ids = reporte_ids or []

    productos_manual = factura.get('productos_manual')
    if isinstance(productos_manual, str):
        try:
            productos_manual = json.loads(productos_manual)
        except Exception:
            productos_manual = None
    productos_manual = productos_manual or []

    if not reporte_ids and not productos_manual:
        raise HTTPException(status_code=400, detail="La factura no tiene reportes de servicio ni productos asociados")

    if reporte_ids:
        db = _get_db()
        cursor = db.cursor(dictionary=True)
        placeholders = ','.join(['%s'] * len(reporte_ids))
        cursor.execute(
            f"SELECT id, tipo_servicio, total, folio, imei, sim_serie, imeis_articulos, sim_series "
            f"FROM reportes_servicio WHERE id IN ({placeholders})",
            tuple(reporte_ids)
        )
        reportes = cursor.fetchall()
        cursor.close()
        db.close()
        if not reportes:
            raise HTTPException(status_code=400, detail="No se encontraron los reportes de servicio asociados a esta factura")
        # r['total'] ya incluye IVA (16%); el PAC vuelve a calcular el IVA sobre
        # el importe que le mandemos, así que aquí se manda la base sin IVA.
        articulos_por_id, articulos_por_nombre = _articulos_catalogo()
        productos = []
        for r in reportes:
            productos.extend(_productos_desde_reporte(r, articulos_por_id, articulos_por_nombre))
        return productos

    return [
        Producto(
            ClaveProdServ=p.get('ClaveProdServ') or "81112100",
            ClaveUnidad=p.get('ClaveUnidad') or "E48",
            Unidad=p.get('Unidad') or "Servicio",
            Descripcion=p.get('Descripcion') or "Servicio",
            ValorUnitario=round(float(p.get('ValorUnitario') or 0), 2),
            Importe=round(float(p.get('ValorUnitario') or 0) * float(p.get('Cantidad') or 1), 2),
            Cantidad=float(p.get('Cantidad') or 1)
        ) for p in productos_manual
    ]


def _cliente_por_factura(factura: dict) -> Optional[dict]:
    """Busca el cliente ligado a una factura. Prefiere factura['cliente_id']
    (FK explícita, puesta desde NuevaPrefactura.vue) — si no existe, cae al
    match por nombre de siempre, para no romper facturas creadas antes de
    tener esa columna."""
    db2 = _get_db()
    cur2 = db2.cursor(dictionary=True)
    if factura.get('cliente_id'):
        cur2.execute("SELECT * FROM clientes WHERE id=%s", (factura['cliente_id'],))
    else:
        cur2.execute("SELECT * FROM clientes WHERE LOWER(nombre)=LOWER(%s) LIMIT 1", (factura['cliente'],))
    row = cur2.fetchone()
    cur2.close()
    db2.close()
    return row


def _resolver_domicilio_regimen_receptor(factura: dict, domicilio_fiscal_receptor, regimen_fiscal_receptor, rfc_cliente):
    """Si el frontend no mandó domicilio/régimen del receptor, NUNCA se debe
    caer al domicilio/régimen del EMISOR (eso produciría un CFDI con los
    datos fiscales de la propia empresa en el campo del cliente). En vez de
    eso, se busca al cliente (por id si la factura lo tiene, si no por
    nombre) y se usan sus datos reales; si tampoco existen ahí, se rechaza —
    mejor bloquear que timbrar mal."""
    domicilio_receptor = domicilio_fiscal_receptor
    regimen_receptor = regimen_fiscal_receptor
    if (not domicilio_receptor or not regimen_receptor) and rfc_cliente != RFC_PUBLICO_GENERAL:
        cliente_row = _cliente_por_factura(factura)
        domicilio_receptor = domicilio_receptor or (cliente_row or {}).get('codigo_postal')
        regimen_receptor = regimen_receptor or (cliente_row or {}).get('regimen_fiscal')
        if not domicilio_receptor or not regimen_receptor:
            raise HTTPException(
                status_code=400,
                detail=f"Faltan datos fiscales del cliente '{factura['cliente']}' (código postal y/o régimen fiscal). Complétalos antes de continuar."
            )
    return domicilio_receptor, regimen_receptor


class TimbrarFacturaPagoRequest(BaseModel):
    rfc_cliente: str
    uso_cfdi: str
    # Sin default: forma/método de pago los debe elegir el usuario en el
    # front para cada factura, nunca asumirse (ver DetalleFactura.vue).
    forma_pago: str
    metodo_pago: str
    domicilio_fiscal_receptor: Optional[str] = None
    regimen_fiscal_receptor: Optional[str] = None


# ── Monitoreo de timbrado ──
# Cuando el PAC rechaza un timbrado (CSD vencido, folio duplicado, datos
# fiscales inválidos, etc.) el error queda visible en la factura en vez de
# perderse en logs — así se detecta un CSD por vencer antes de que se
# acumulen varias facturas atoradas.
def _registrar_error_timbrado(factura_id: int, mensaje: str) -> None:
    db = _get_db()
    cursor = db.cursor()
    try:
        cursor.execute("ALTER TABLE facturas_pago ADD COLUMN ultimo_error_timbrado TEXT NULL")
    except Exception:
        pass
    try:
        cursor.execute("ALTER TABLE facturas_pago ADD COLUMN ultimo_error_timbrado_fecha DATETIME NULL")
    except Exception:
        pass
    cursor.execute(
        "UPDATE facturas_pago SET ultimo_error_timbrado=%s, ultimo_error_timbrado_fecha=NOW() WHERE id=%s",
        (mensaje[:2000], factura_id)
    )
    db.commit()
    cursor.close()
    db.close()


def _limpiar_error_timbrado(cursor, factura_id: int) -> None:
    try:
        cursor.execute("ALTER TABLE facturas_pago ADD COLUMN ultimo_error_timbrado TEXT NULL")
    except Exception:
        pass
    try:
        cursor.execute("ALTER TABLE facturas_pago ADD COLUMN ultimo_error_timbrado_fecha DATETIME NULL")
    except Exception:
        pass
    cursor.execute(
        "UPDATE facturas_pago SET ultimo_error_timbrado=NULL, ultimo_error_timbrado_fecha=NULL WHERE id=%s",
        (factura_id,)
    )


@app.post("/facturas-pago/{factura_id}/generar-prefactura")
def generar_prefactura_factura_pago(factura_id: int, data: TimbrarFacturaPagoRequest, current=Depends(get_current_user)):
    """Crea el borrador en el PAC para poder previsualizar el PDF antes de
    timbrar. Solo disponible con Facturapi — SW/FiscalAPI no
    tienen modo borrador; ahí el PDF solo existe después de timbrar."""
    proveedor = os.getenv("PAC_PROVIDER", "sw").strip().lower()
    if proveedor != "facturapi":
        raise HTTPException(
            status_code=400,
            detail="La vista previa de PDF antes de timbrar solo está disponible con Facturapi (PAC_PROVIDER=facturapi)"
        )

    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    for _col_sql in (
        "ALTER TABLE facturas_pago ADD COLUMN facturapi_draft_id VARCHAR(50) NULL",
        "ALTER TABLE facturas_pago ADD COLUMN domicilio_fiscal_receptor VARCHAR(10) NULL",
        "ALTER TABLE facturas_pago ADD COLUMN rfc_cliente VARCHAR(20) NULL",
        "ALTER TABLE facturas_pago ADD COLUMN uso_cfdi VARCHAR(5) NULL",
        "ALTER TABLE facturas_pago ADD COLUMN forma_pago VARCHAR(5) NULL",
        "ALTER TABLE facturas_pago ADD COLUMN metodo_pago VARCHAR(5) NULL",
        "ALTER TABLE facturas_pago ADD COLUMN regimen_fiscal_receptor VARCHAR(3) NULL",
    ):
        try:
            cursor.execute(_col_sql)
        except Exception:
            pass

    cursor.execute("SELECT * FROM facturas_pago WHERE id=%s", (factura_id,))
    factura = cursor.fetchone()
    cursor.close()
    db.close()
    if not factura:
        raise HTTPException(status_code=404, detail="Factura no encontrada")
    if factura.get('status') != 'Pendiente timbre':
        raise HTTPException(status_code=400, detail="Solo se puede generar la prefactura de una factura en estatus 'Pendiente timbre'")

    productos = _productos_de_factura(factura)
    domicilio_receptor, regimen_receptor = _resolver_domicilio_regimen_receptor(
        factura, data.domicilio_fiscal_receptor, data.regimen_fiscal_receptor, data.rfc_cliente
    )

    facturapi_customer_id = None
    if data.rfc_cliente != RFC_PUBLICO_GENERAL:
        try:
            facturapi_customer_id = (_cliente_por_factura(factura) or {}).get('facturapi_customer_id')
        except Exception:
            facturapi_customer_id = None

    try:
        borrador = _facturapi_crear_borrador(
            nombre_cliente=factura['cliente'],
            rfc_cliente=data.rfc_cliente,
            uso_cfdi=data.uso_cfdi,
            metodo_pago=data.metodo_pago,
            forma_pago=data.forma_pago,
            productos=productos,
            serie="F",
            folio=str(factura_id),
            domicilio_fiscal_receptor=domicilio_receptor,
            regimen_fiscal_receptor=regimen_receptor,
            facturapi_customer_id=facturapi_customer_id,
        )
    except Exception as e:
        mensaje_error = e.detail if isinstance(e, HTTPException) else str(e)
        _registrar_error_timbrado(factura_id, str(mensaje_error))
        raise

    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute(
        """UPDATE facturas_pago
           SET facturapi_draft_id=%s, rfc_cliente=%s, uso_cfdi=%s, forma_pago=%s, metodo_pago=%s,
               domicilio_fiscal_receptor=%s, regimen_fiscal_receptor=%s
           WHERE id=%s""",
        (borrador['draft_id'], data.rfc_cliente, borrador['uso_cfdi'], data.forma_pago, data.metodo_pago,
         domicilio_receptor, regimen_receptor, factura_id)
    )
    _limpiar_error_timbrado(cursor, factura_id)
    db.commit()
    cursor.close()
    db.close()

    return {
        "message": "Prefactura generada",
        "id": factura_id,
        "draft_id": borrador['draft_id'],
        "is_ready_to_stamp": borrador['is_ready_to_stamp'],
    }


@app.get("/facturas-pago/{factura_id}/prefactura-pdf")
def prefactura_pdf_factura_pago(factura_id: int):
    """PDF del borrador generado con /generar-prefactura, sin timbrar todavía."""
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT facturapi_draft_id FROM facturas_pago WHERE id=%s", (factura_id,))
    row = cursor.fetchone()
    cursor.close()
    db.close()
    if not row:
        raise HTTPException(status_code=404, detail="Factura no encontrada")
    if not row.get('facturapi_draft_id'):
        raise HTTPException(status_code=400, detail="Todavía no se ha generado la prefactura. Usa 'Generar prefactura' primero.")

    pdf_bytes = _facturapi_obtener_pdf_borrador(row['facturapi_draft_id'])
    from fastapi.responses import Response
    return Response(content=pdf_bytes, media_type="application/pdf")


@app.post("/facturas-pago/{factura_id}/timbrar")
def timbrar_factura_pago(factura_id: int, data: TimbrarFacturaPagoRequest, current=Depends(get_current_user)):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    for _col_sql in (
        "ALTER TABLE facturas_pago ADD COLUMN rfc_cliente VARCHAR(20) NULL",
        "ALTER TABLE facturas_pago ADD COLUMN uso_cfdi VARCHAR(5) NULL",
        "ALTER TABLE facturas_pago ADD COLUMN forma_pago VARCHAR(5) NULL",
        "ALTER TABLE facturas_pago ADD COLUMN metodo_pago VARCHAR(5) NULL",
        "ALTER TABLE facturas_pago ADD COLUMN cfdi_uuid VARCHAR(36) NULL",
        "ALTER TABLE facturas_pago ADD COLUMN cfdi_xml_path VARCHAR(255) NULL",
        "ALTER TABLE facturas_pago ADD COLUMN cfdi_pdf_path VARCHAR(255) NULL",
        "ALTER TABLE facturas_pago ADD COLUMN cfdi_fecha_certificacion VARCHAR(25) NULL",
        "ALTER TABLE facturas_pago ADD COLUMN cfdi_no_certificado_sat VARCHAR(25) NULL",
        "ALTER TABLE facturas_pago ADD COLUMN cfdi_rfc_pac VARCHAR(20) NULL",
        "ALTER TABLE facturas_pago ADD COLUMN regimen_fiscal_receptor VARCHAR(3) NULL",
        "ALTER TABLE facturas_pago ADD COLUMN timbrado_por VARCHAR(100) NULL",
        "ALTER TABLE facturas_pago ADD COLUMN timbrado_fecha DATETIME NULL",
        "ALTER TABLE facturas_pago ADD COLUMN facturapi_draft_id VARCHAR(50) NULL",
        "ALTER TABLE facturas_pago ADD COLUMN ultimo_error_timbrado TEXT NULL",
        "ALTER TABLE facturas_pago ADD COLUMN ultimo_error_timbrado_fecha DATETIME NULL",
    ):
        try:
            cursor.execute(_col_sql)
        except Exception:
            pass

    cursor.execute("SELECT * FROM facturas_pago WHERE id=%s", (factura_id,))
    factura = cursor.fetchone()
    cursor.close()
    db.close()
    if not factura:
        raise HTTPException(status_code=404, detail="Factura no encontrada")
    if factura.get('status') == 'Timbrado':
        raise HTTPException(status_code=400, detail="La factura ya está timbrada")
    if factura.get('status') == 'Timbrando':
        raise HTTPException(status_code=409, detail="Esta factura ya se está timbrando (otra solicitud en curso). Espera unos segundos y refresca.")

    proveedor = os.getenv("PAC_PROVIDER", "sw").strip().lower()
    draft_id = factura.get('facturapi_draft_id') if proveedor == 'facturapi' else None

    if not draft_id:
        # Sin prefactura previa (SW/FiscalAPI, o Facturapi al que se le saltó
        # el paso de /generar-prefactura): arma los productos y valida el
        # domicilio/régimen del receptor antes de reservar el folio.
        productos = _productos_de_factura(factura)
        domicilio_receptor, regimen_receptor = _resolver_domicilio_regimen_receptor(
            factura, data.domicilio_fiscal_receptor, data.regimen_fiscal_receptor, data.rfc_cliente
        )
    else:
        # Ya se generó el borrador con /generar-prefactura — se timbra el
        # mismo borrador que el usuario ya vio en el PDF de vista previa,
        # con los mismos datos fiscales que se guardaron en ese momento.
        productos = None
        domicilio_receptor = factura.get('domicilio_fiscal_receptor')
        regimen_receptor = factura.get('regimen_fiscal_receptor')

    # Reserva la factura antes de llamar al PAC: si dos solicitudes llegan casi
    # simultáneas (doble-click, reintento automático), la segunda ve status
    # 'Timbrando' y se rechaza en vez de generar dos CFDIs para el mismo folio.
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute("UPDATE facturas_pago SET status='Timbrando' WHERE id=%s AND status='Pendiente timbre'", (factura_id,))
    db.commit()
    reservada = cursor.rowcount == 1
    cursor.close()
    db.close()
    if not reservada:
        raise HTTPException(status_code=409, detail="Esta factura ya se está timbrando o cambió de estatus. Refresca e intenta de nuevo.")

    rfc_cliente_final = factura.get('rfc_cliente') if draft_id else data.rfc_cliente
    uso_cfdi_final = factura.get('uso_cfdi') if draft_id else data.uso_cfdi
    forma_pago_final = factura.get('forma_pago') if draft_id else data.forma_pago
    metodo_pago_final = factura.get('metodo_pago') if draft_id else data.metodo_pago

    try:
        if draft_id:
            resultado = _facturapi_timbrar_borrador(draft_id)
        else:
            resultado = _construir_y_timbrar_cfdi(
                nombre_cliente=factura['cliente'],
                rfc_cliente=data.rfc_cliente,
                uso_cfdi=data.uso_cfdi,
                metodo_pago=data.metodo_pago,
                forma_pago=data.forma_pago,
                productos=productos,
                serie="F",
                folio=str(factura_id),
                domicilio_fiscal_receptor=domicilio_receptor,
                regimen_fiscal_receptor=regimen_receptor,
            )
    except Exception as e:
        # El PAC falló o faltaron datos: liberar la reserva 'Timbrando' para
        # que la factura vuelva a quedar disponible y se pueda reintentar.
        db_revert = get_db_connection()
        cur_revert = db_revert.cursor()
        cur_revert.execute("UPDATE facturas_pago SET status='Pendiente timbre' WHERE id=%s AND status='Timbrando'", (factura_id,))
        db_revert.commit()
        cur_revert.close()
        db_revert.close()
        mensaje_error = e.detail if isinstance(e, HTTPException) else str(e)
        _registrar_error_timbrado(factura_id, str(mensaje_error))
        raise

    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute(
        """UPDATE facturas_pago
           SET status='Timbrado', rfc_cliente=%s, uso_cfdi=%s, forma_pago=%s, metodo_pago=%s,
               cfdi_uuid=%s, cfdi_xml_path=%s, cfdi_pdf_path=%s,
               cfdi_fecha_certificacion=%s, cfdi_no_certificado_sat=%s, cfdi_rfc_pac=%s,
               regimen_fiscal_receptor=%s, timbrado_por=%s, timbrado_fecha=NOW()
           WHERE id=%s""",
        (rfc_cliente_final, uso_cfdi_final, forma_pago_final, metodo_pago_final,
         resultado['uuid'], resultado['xml_path'], resultado['pdf_path'],
         resultado['fecha_certificacion'], resultado['no_certificado_sat'], resultado['rfc_pac'],
         regimen_receptor, current.get('username'), factura_id)
    )
    _limpiar_error_timbrado(cursor, factura_id)
    db.commit()
    cursor.close()
    db.close()

    return {
        "message": "Factura timbrada correctamente",
        "id": factura_id,
        "status": "Timbrado",
        "uuid": resultado['uuid'],
        "xml_url": build_public_url(resultado['xml_path']),
        "pdf_url": build_public_url(resultado['pdf_path'])
    }


# ── Complementos de pago (REP) — facturas PPD ──
class RegistrarPagoPpdRequest(BaseModel):
    fecha_pago: str  # YYYY-MM-DD
    forma_pago: str  # catálogo c_FormaPago
    monto: float
    numero_operacion: Optional[str] = None


def _serializar_pago_ppd(r: dict) -> dict:
    for campo in ('fecha_pago', 'fecha_registro', 'ultimo_error_timbrado_fecha', 'cfdi_cancelacion_fecha'):
        if r.get(campo) and hasattr(r[campo], 'isoformat'):
            r[campo] = r[campo].isoformat()
    for campo in ('monto', 'saldo_anterior', 'saldo_insoluto'):
        if r.get(campo) is not None:
            r[campo] = float(r[campo])
    return r


@app.get("/facturas-pago/{factura_id}/pagos-ppd")
def listar_pagos_ppd(factura_id: int):
    db = _get_db()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT * FROM pagos_ppd WHERE factura_id=%s ORDER BY parcialidad ASC", (factura_id,))
    rows = [_serializar_pago_ppd(r) for r in cursor.fetchall()]
    cursor.close()
    db.close()
    return rows


@app.post("/facturas-pago/{factura_id}/pagos-ppd")
def registrar_pago_ppd(factura_id: int, data: RegistrarPagoPpdRequest, current=Depends(get_current_user)):
    """Registra un abono a una factura PPD y timbra su complemento de pago
    (REP) en Facturapi — el CFDI tipo 'P' que el SAT exige cada vez que se
    cobra algo de una factura emitida con MetodoPago=PPD. Cuando el saldo
    llega a 0, la factura se marca 'pagado' sola; ya no depende del toggle
    manual (ver DetalleFactura.vue)."""
    if os.getenv("PAC_PROVIDER", "sw").strip().lower() != "facturapi":
        raise HTTPException(status_code=400, detail="Los complementos de pago (REP) solo están disponibles con Facturapi (PAC_PROVIDER=facturapi)")
    db = _get_db()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT * FROM facturas_pago WHERE id=%s", (factura_id,))
    factura = cursor.fetchone()
    if not factura:
        cursor.close(); db.close()
        raise HTTPException(status_code=404, detail="Factura no encontrada")
    if factura.get('status') != 'Timbrado':
        cursor.close(); db.close()
        raise HTTPException(status_code=400, detail="Solo se pueden registrar pagos de una factura ya timbrada")
    if (factura.get('metodo_pago') or '').upper() != 'PPD':
        cursor.close(); db.close()
        raise HTTPException(status_code=400, detail="Esta factura no es PPD — no requiere complemento de pago")
    if not factura.get('cfdi_uuid'):
        cursor.close(); db.close()
        raise HTTPException(status_code=400, detail="La factura no tiene UUID de timbrado")
    if (factura.get('rfc_cliente') or '') == RFC_PUBLICO_GENERAL:
        cursor.close(); db.close()
        raise HTTPException(status_code=400, detail="No se puede emitir complemento de pago a público en general — el receptor debe estar identificado")

    cursor.execute(
        "SELECT COALESCE(SUM(monto),0) AS pagado, COUNT(*) AS n FROM pagos_ppd WHERE factura_id=%s AND status='Timbrado'",
        (factura_id,)
    )
    acumulado = cursor.fetchone()
    total_pagado_previo = float(acumulado['pagado'] or 0)
    parcialidad = int(acumulado['n'] or 0) + 1
    saldo_anterior = round(float(factura['total']) - total_pagado_previo, 2)

    if data.monto <= 0:
        cursor.close(); db.close()
        raise HTTPException(status_code=400, detail="El monto debe ser mayor a cero")
    if data.monto > saldo_anterior + 0.01:
        cursor.close(); db.close()
        raise HTTPException(status_code=400, detail=f"El monto excede el saldo pendiente (${saldo_anterior:.2f})")

    facturapi_customer_id = (_cliente_por_factura(factura) or {}).get('facturapi_customer_id')
    cursor.close()
    db.close()
    if not facturapi_customer_id:
        raise HTTPException(status_code=400, detail="El cliente no está sincronizado con Facturapi — sincronízalo primero desde Clientes")

    saldo_insoluto = round(saldo_anterior - data.monto, 2)

    # Reserva la fila antes de llamar al PAC, mismo patrón que timbrar_factura_pago:
    # si el timbrado falla, el error queda visible en vez de perderse.
    db = _get_db()
    cursor = db.cursor()
    cursor.execute(
        """INSERT INTO pagos_ppd (factura_id, fecha_pago, forma_pago, monto, numero_operacion,
               saldo_anterior, saldo_insoluto, parcialidad, status, registrado_por)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'Timbrando',%s)""",
        (factura_id, data.fecha_pago, data.forma_pago, data.monto, data.numero_operacion,
         saldo_anterior, saldo_insoluto, parcialidad, current.get('username'))
    )
    db.commit()
    pago_id = cursor.lastrowid
    cursor.close()
    db.close()

    try:
        resultado = _facturapi_crear_y_timbrar_rep(
            customer_id=facturapi_customer_id, uuid_factura=factura['cfdi_uuid'], parcialidad=parcialidad,
            saldo_anterior=saldo_anterior, monto=data.monto, fecha_pago=data.fecha_pago,
            forma_pago=data.forma_pago, numero_operacion=data.numero_operacion,
        )
    except Exception as e:
        mensaje_error = e.detail if isinstance(e, HTTPException) else str(e)
        db_err = _get_db()
        cur_err = db_err.cursor()
        cur_err.execute(
            "UPDATE pagos_ppd SET status='Error', ultimo_error_timbrado=%s, ultimo_error_timbrado_fecha=NOW() WHERE id=%s",
            (str(mensaje_error)[:2000], pago_id)
        )
        db_err.commit()
        cur_err.close()
        db_err.close()
        raise

    db = _get_db()
    cursor = db.cursor()
    cursor.execute(
        """UPDATE pagos_ppd SET status='Timbrado', facturapi_invoice_id=%s, cfdi_uuid=%s,
               cfdi_xml_path=%s, cfdi_pdf_path=%s, ultimo_error_timbrado=NULL, ultimo_error_timbrado_fecha=NULL
           WHERE id=%s""",
        (resultado['facturapi_invoice_id'], resultado['uuid'], resultado['xml_path'], resultado['pdf_path'], pago_id)
    )
    factura_liquidada = saldo_insoluto <= 0.01
    if factura_liquidada:
        cursor.execute("UPDATE facturas_pago SET pagado=1 WHERE id=%s", (factura_id,))
    db.commit()
    cursor.close()
    db.close()

    return {
        "message": "Complemento de pago timbrado correctamente",
        "id": pago_id,
        "uuid": resultado['uuid'],
        "saldo_insoluto": saldo_insoluto,
        "factura_liquidada": factura_liquidada,
    }


class CancelarPagoPpdRequest(BaseModel):
    motivo: str = "02"
    folio_sustitucion: Optional[str] = None


@app.post("/facturas-pago/{factura_id}/pagos-ppd/{pago_id}/cancelar")
def cancelar_pago_ppd(factura_id: int, pago_id: int, data: CancelarPagoPpdRequest, current=Depends(get_current_user)):
    if data.motivo not in ("01", "02", "03", "04"):
        raise HTTPException(status_code=400, detail="Motivo inválido. Valores: 01, 02, 03, 04")
    if data.motivo == "01" and not data.folio_sustitucion:
        raise HTTPException(status_code=400, detail="El motivo 01 requiere 'folio_sustitucion' (UUID del complemento de pago que sustituye)")

    db = _get_db()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT * FROM pagos_ppd WHERE id=%s AND factura_id=%s", (pago_id, factura_id))
    pago = cursor.fetchone()
    cursor.close()
    db.close()
    if not pago:
        raise HTTPException(status_code=404, detail="Pago no encontrado")
    if pago.get('status') != 'Timbrado':
        raise HTTPException(status_code=400, detail="Solo se puede cancelar un complemento ya timbrado")

    resultado = _facturapi_cancelar_cfdi(pago['facturapi_invoice_id'], data.motivo, data.folio_sustitucion)

    db = _get_db()
    cursor = db.cursor()
    for _col_sql in (
        "ALTER TABLE pagos_ppd ADD COLUMN cfdi_cancelacion_motivo VARCHAR(2) NULL",
        "ALTER TABLE pagos_ppd ADD COLUMN cfdi_cancelacion_estatus VARCHAR(20) NULL",
        "ALTER TABLE pagos_ppd ADD COLUMN cfdi_cancelacion_fecha DATETIME NULL",
        "ALTER TABLE pagos_ppd ADD COLUMN cancelado_por VARCHAR(100) NULL",
        "ALTER TABLE pagos_ppd ADD COLUMN cfdi_acuse_cancelacion_xml_path VARCHAR(500) NULL",
        "ALTER TABLE pagos_ppd ADD COLUMN cfdi_acuse_cancelacion_pdf_path VARCHAR(500) NULL",
    ):
        try:
            cursor.execute(_col_sql)
        except Exception:
            pass
    cursor.execute(
        """UPDATE pagos_ppd
           SET status='Cancelado', cfdi_cancelacion_motivo=%s, cfdi_cancelacion_estatus=%s, cfdi_cancelacion_fecha=NOW(),
               cancelado_por=%s, cfdi_acuse_cancelacion_xml_path=%s, cfdi_acuse_cancelacion_pdf_path=%s
           WHERE id=%s""",
        (data.motivo, resultado["estatus"], current.get('username'),
         resultado["acuse_xml_path"], resultado["acuse_pdf_path"], pago_id)
    )
    # Si esta factura ya se había marcado 'pagado' gracias a este complemento,
    # se revierte — mejor forzar una revisión manual que dejar 'pagado'
    # mintiendo sobre un CFDI de pago que ya no existe ante el SAT.
    cursor.execute("UPDATE facturas_pago SET pagado=0 WHERE id=%s", (factura_id,))

    # Los complementos restantes quedan con saldo_anterior/saldo_insoluto/
    # parcialidad calculados contra uno que ya no cuenta — se recalcula la
    # cadena completa contra los que siguen 'Timbrado', en el mismo orden.
    cursor.execute("SELECT total FROM facturas_pago WHERE id=%s", (factura_id,))
    factura_total = float(cursor.fetchone()[0])
    cursor.execute(
        "SELECT id, monto FROM pagos_ppd WHERE factura_id=%s AND status='Timbrado' ORDER BY parcialidad ASC, id ASC",
        (factura_id,)
    )
    acumulado = 0.0
    for idx, (pid, monto) in enumerate(cursor.fetchall(), start=1):
        saldo_anterior = round(factura_total - acumulado, 2)
        acumulado += float(monto)
        saldo_insoluto = round(factura_total - acumulado, 2)
        cursor.execute(
            "UPDATE pagos_ppd SET parcialidad=%s, saldo_anterior=%s, saldo_insoluto=%s WHERE id=%s",
            (idx, saldo_anterior, saldo_insoluto, pid)
        )
    db.commit()
    cursor.close()
    db.close()
    return {"message": "Complemento de pago cancelado", **resultado}


@app.post("/facturas-pago/{factura_id}/pagos-ppd/{pago_id}/verificar-cancelacion")
def verificar_cancelacion_pago_ppd(factura_id: int, pago_id: int, current=Depends(get_current_user)):
    """Igual que /facturas-pago/{id}/verificar-cancelacion pero para un
    complemento de pago (REP) — vuelve a preguntarle a Facturapi el estatus
    de la cancelación y descarga el acuse en cuanto el SAT la acepte."""
    db = _get_db()
    cursor = db.cursor(dictionary=True)
    cursor.execute(
        "SELECT id, status, facturapi_invoice_id, cfdi_acuse_cancelacion_xml_path, cfdi_acuse_cancelacion_pdf_path "
        "FROM pagos_ppd WHERE id=%s AND factura_id=%s", (pago_id, factura_id)
    )
    pago = cursor.fetchone()
    cursor.close()
    db.close()
    if not pago:
        raise HTTPException(status_code=404, detail="Pago no encontrado")
    if pago.get("status") != "Cancelado":
        raise HTTPException(status_code=400, detail="Solo aplica a complementos de pago cancelados")
    if not pago.get("facturapi_invoice_id"):
        raise HTTPException(status_code=400, detail="El complemento no tiene id de Facturapi")

    estatus = _facturapi_verificar_cancelacion(pago["facturapi_invoice_id"])

    xml_path = pago.get("cfdi_acuse_cancelacion_xml_path")
    pdf_path = pago.get("cfdi_acuse_cancelacion_pdf_path")
    if estatus == "accepted" and not (xml_path and pdf_path):
        nuevo_xml, nuevo_pdf = _facturapi_descargar_acuse_cancelacion(pago["facturapi_invoice_id"])
        xml_path = nuevo_xml or xml_path
        pdf_path = nuevo_pdf or pdf_path

    db = _get_db()
    cursor = db.cursor()
    cursor.execute(
        "UPDATE pagos_ppd SET cfdi_cancelacion_estatus=%s, cfdi_acuse_cancelacion_xml_path=%s, cfdi_acuse_cancelacion_pdf_path=%s WHERE id=%s",
        (estatus, xml_path, pdf_path, pago_id)
    )
    db.commit()
    cursor.close()
    db.close()

    return {"message": "Estatus actualizado", "estatus": estatus, "acuse_xml_path": xml_path, "acuse_pdf_path": pdf_path}


class CancelarFacturaPagoRequest(BaseModel):
    motivo: str
    folio_sustitucion: Optional[str] = None


@app.post("/facturas-pago/{factura_id}/cancelar")
def cancelar_factura_pago(factura_id: int, data: CancelarFacturaPagoRequest, current=Depends(get_current_user)):
    """Cancela un CFDI ya timbrado ante el SAT. Usa el proveedor configurado en PAC_PROVIDER (sw | facturapi)."""
    if data.motivo not in ("01", "02", "03", "04"):
        raise HTTPException(status_code=400, detail="Motivo inválido. Valores: 01, 02, 03, 04")
    if data.motivo == "01" and not data.folio_sustitucion:
        raise HTTPException(status_code=400, detail="El motivo 01 requiere 'folio_sustitucion' (UUID de la factura que sustituye)")

    db = get_db_connection()
    cursor = db.cursor(dictionary=True)

    cursor.execute("SELECT id, username, perfil FROM usuarios WHERE id=%s", (current["user_id"],))
    user = cursor.fetchone()
    if not user or user.get("perfil") != "Admin":
        cursor.close(); db.close()
        raise HTTPException(status_code=403, detail="No autorizado")

    for _col_sql in (
        "ALTER TABLE facturas_pago ADD COLUMN cfdi_cancelacion_motivo VARCHAR(2) NULL",
        "ALTER TABLE facturas_pago ADD COLUMN cfdi_cancelacion_estatus VARCHAR(20) NULL",
        "ALTER TABLE facturas_pago ADD COLUMN cfdi_cancelacion_fecha DATETIME NULL",
        "ALTER TABLE facturas_pago ADD COLUMN cancelado_por VARCHAR(100) NULL",
        "ALTER TABLE facturas_pago ADD COLUMN cfdi_acuse_cancelacion_xml_path VARCHAR(500) NULL",
        "ALTER TABLE facturas_pago ADD COLUMN cfdi_acuse_cancelacion_pdf_path VARCHAR(500) NULL",
        "ALTER TABLE facturas_pago MODIFY COLUMN cfdi_cancelacion_estatus VARCHAR(20) NULL",
    ):
        try:
            cursor.execute(_col_sql)
        except Exception:
            pass

    cursor.execute("SELECT id, status, cfdi_uuid, facturapi_draft_id FROM facturas_pago WHERE id=%s", (factura_id,))
    factura = cursor.fetchone()
    if not factura:
        cursor.close(); db.close()
        raise HTTPException(status_code=404, detail="Factura no encontrada")
    if factura.get("status") != "Timbrado":
        cursor.close(); db.close()
        raise HTTPException(status_code=400, detail="Solo se puede cancelar una factura con status 'Timbrado'")
    if not factura.get("cfdi_uuid"):
        cursor.close(); db.close()
        raise HTTPException(status_code=400, detail="La factura no tiene UUID de CFDI")

    cursor.execute("SELECT COUNT(*) AS n FROM pagos_ppd WHERE factura_id=%s AND status='Timbrado'", (factura_id,))
    if cursor.fetchone()["n"] > 0:
        cursor.close(); db.close()
        raise HTTPException(status_code=400, detail="Esta factura tiene complementos de pago (REP) timbrados — cancélalos primero")
    cursor.close()
    db.close()

    proveedor = os.getenv("PAC_PROVIDER", "sw").strip().lower()
    if proveedor == "facturapi":
        if not factura.get("facturapi_draft_id"):
            raise HTTPException(status_code=400, detail="La factura no tiene id de Facturapi; no se puede cancelar por esta vía")
        resultado_cancel = _facturapi_cancelar_cfdi(factura["facturapi_draft_id"], data.motivo, data.folio_sustitucion)
    elif proveedor == "fiscalapi":
        raise HTTPException(status_code=501, detail="Cancelación no implementada para FiscalAPI")
    else:
        resultado_cancel = _sw_cancelar_cfdi(factura["cfdi_uuid"], data.motivo, data.folio_sustitucion)

    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute(
        """UPDATE facturas_pago
           SET status='Cancelado', cfdi_cancelacion_motivo=%s, cfdi_cancelacion_estatus=%s, cfdi_cancelacion_fecha=NOW(),
               cancelado_por=%s, cfdi_acuse_cancelacion_xml_path=%s, cfdi_acuse_cancelacion_pdf_path=%s
           WHERE id=%s""",
        (data.motivo, resultado_cancel["estatus"], user.get('username'),
         resultado_cancel["acuse_xml_path"], resultado_cancel["acuse_pdf_path"], factura_id)
    )
    db.commit()
    cursor.close()
    db.close()

    return {
        "message": "Factura cancelada correctamente",
        "id": factura_id,
        "status": "Cancelado",
        "estatus": resultado_cancel["estatus"],
        "acuse_xml_path": resultado_cancel["acuse_xml_path"],
        "acuse_pdf_path": resultado_cancel["acuse_pdf_path"],
    }


@app.post("/facturas-pago/{factura_id}/verificar-cancelacion")
def verificar_cancelacion_factura(factura_id: int, current=Depends(get_current_user)):
    """Vuelve a consultar al PAC el estatus de una cancelación (útil cuando
    quedó en 'pending'/'verifying' al cancelar) y descarga el acuse en
    cuanto el SAT la acepte."""
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute(
        "SELECT id, status, facturapi_draft_id, cfdi_acuse_cancelacion_xml_path, cfdi_acuse_cancelacion_pdf_path "
        "FROM facturas_pago WHERE id=%s", (factura_id,)
    )
    factura = cursor.fetchone()
    cursor.close()
    db.close()
    if not factura:
        raise HTTPException(status_code=404, detail="Factura no encontrada")
    if factura.get("status") != "Cancelado":
        raise HTTPException(status_code=400, detail="Solo aplica a facturas canceladas")

    proveedor = os.getenv("PAC_PROVIDER", "sw").strip().lower()
    if proveedor != "facturapi":
        return {
            "message": "Verificación en vivo solo disponible para Facturapi.",
            "estatus": None,
            "acuse_xml_path": factura.get("cfdi_acuse_cancelacion_xml_path"),
            "acuse_pdf_path": factura.get("cfdi_acuse_cancelacion_pdf_path"),
        }
    if not factura.get("facturapi_draft_id"):
        raise HTTPException(status_code=400, detail="La factura no tiene id de Facturapi")

    estatus = _facturapi_verificar_cancelacion(factura["facturapi_draft_id"])

    xml_path = factura.get("cfdi_acuse_cancelacion_xml_path")
    pdf_path = factura.get("cfdi_acuse_cancelacion_pdf_path")
    if estatus == "accepted" and not (xml_path and pdf_path):
        nuevo_xml, nuevo_pdf = _facturapi_descargar_acuse_cancelacion(factura["facturapi_draft_id"])
        xml_path = nuevo_xml or xml_path
        pdf_path = nuevo_pdf or pdf_path

    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute(
        "UPDATE facturas_pago SET cfdi_cancelacion_estatus=%s, cfdi_acuse_cancelacion_xml_path=%s, cfdi_acuse_cancelacion_pdf_path=%s WHERE id=%s",
        (estatus, xml_path, pdf_path, factura_id)
    )
    db.commit()
    cursor.close()
    db.close()

    return {"message": "Estatus actualizado", "estatus": estatus, "acuse_xml_path": xml_path, "acuse_pdf_path": pdf_path}


class EnviarCfdiFacturaRequest(BaseModel):
    correo: str


@app.post("/facturas-pago/{factura_id}/enviar-cfdi")
def enviar_cfdi_factura(factura_id: int, data: EnviarCfdiFacturaRequest, current=Depends(get_current_user)):
    """Reenvía el XML+PDF del CFDI ya timbrado al correo indicado. Requiere
    SMTP_USER/SMTP_PASS en el entorno — sin eso no hay forma de mandar correo."""
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute(
        "SELECT status, cliente, cfdi_uuid, cfdi_xml_path, cfdi_pdf_path FROM facturas_pago WHERE id=%s",
        (factura_id,)
    )
    factura = cursor.fetchone()
    cursor.close()
    db.close()
    if not factura:
        raise HTTPException(status_code=404, detail="Factura no encontrada")
    if factura.get('status') != 'Timbrado' or not factura.get('cfdi_xml_path'):
        raise HTTPException(status_code=400, detail="Solo se puede enviar el CFDI de una factura ya timbrada")

    smtp_server = os.getenv("SMTP_SERVER", "smtpout.secureserver.net")
    smtp_port = int(os.getenv("SMTP_PORT", "465"))
    smtp_user = os.getenv("SMTP_USER", "")
    smtp_pass = os.getenv("SMTP_PASS", "")
    if not (smtp_user and smtp_pass):
        raise HTTPException(status_code=500, detail="Envío de correo no configurado (faltan SMTP_USER/SMTP_PASS en el entorno)")

    from email.mime.multipart import MIMEMultipart
    from email.mime.application import MIMEApplication

    msg = MIMEMultipart()
    msg["Subject"] = f"CFDI — {factura.get('cliente') or 'Factura'} — {factura.get('cfdi_uuid') or factura_id}"
    msg["From"] = smtp_user
    msg["To"] = data.correo
    msg.attach(MIMEText(
        f"Hola,\n\nAdjuntamos el XML y PDF del CFDI de tu factura.\nUUID: {factura.get('cfdi_uuid') or '-'}\n\nSaludos."
    ))

    adjuntos = (
        (factura.get('cfdi_xml_path'), f"CFDI_{factura_id}.xml"),
        (factura.get('cfdi_pdf_path'), f"CFDI_{factura_id}.pdf"),
    )
    for rel_path, filename in adjuntos:
        if not rel_path:
            continue
        try:
            with open(rel_path, 'rb') as f:
                part = MIMEApplication(f.read())
                part.add_header('Content-Disposition', 'attachment', filename=filename)
                msg.attach(part)
        except FileNotFoundError:
            continue

    try:
        with smtplib.SMTP_SSL(smtp_server, smtp_port) as server:
            server.login(smtp_user, smtp_pass)
            server.sendmail(smtp_user, [data.correo], msg.as_string())
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"No se pudo enviar el correo: {e}")

    return {"message": "CFDI enviado correctamente", "correo": data.correo}


@app.put("/facturas-pago/{factura_id}/status")
def actualizar_status_factura_pago(factura_id: int, data: dict = Body(...)):
    new_status = data.get('status', '').strip()
    if new_status not in ('Pendiente timbre', 'Cancelado'):
        raise HTTPException(status_code=400, detail="Status inválido. Usa POST /facturas-pago/{id}/timbrar para timbrar. Valores manuales: Pendiente timbre, Cancelado")
    db = get_db_connection()
    cursor = db.cursor()
    if new_status == 'Cancelado':
        cursor.execute("UPDATE facturas_pago SET status=%s, reporte_ids=%s WHERE id=%s", (new_status, json.dumps([]), factura_id))
    else:
        cursor.execute("UPDATE facturas_pago SET status=%s WHERE id=%s", (new_status, factura_id))
    db.commit()
    affected = cursor.rowcount
    cursor.close()
    db.close()
    if affected == 0:
        raise HTTPException(status_code=404, detail="Factura no encontrada")
    return {"message": "Status actualizado", "id": factura_id, "status": new_status}

@app.put("/facturas-pago/{factura_id}/lugar-pago")
def actualizar_lugar_pago_factura(factura_id: int, data: dict = Body(...)):
    lugar_pago = data.get('lugar_pago', '').strip()
    lugares_validos = ['ASP Vianey', 'ASP Renovaciones', 'Comercializadora', 'BBVA PAU', 'Mercadopago Victor', 'Mercadopago Eliseo', 'Efectivo oficina']
    if lugar_pago and lugar_pago not in lugares_validos:
        raise HTTPException(status_code=400, detail=f"Lugar de pago inválido. Valores: {', '.join(lugares_validos)}")
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute("UPDATE facturas_pago SET lugar_pago=%s WHERE id=%s", (lugar_pago if lugar_pago else None, factura_id))
    db.commit()
    affected = cursor.rowcount
    cursor.close()
    db.close()
    if affected == 0:
        raise HTTPException(status_code=404, detail="Factura no encontrada")
    return {"message": "Lugar de pago actualizado", "id": factura_id, "lugar_pago": lugar_pago or None}

@app.put("/facturas-pago/{factura_id}/editar-campos")
def editar_campos_factura(factura_id: int, data: dict = Body(...)):
    """Edición manual de cliente/total desde la tabla unificada de Comprobantes."""
    campos = []
    valores = []
    if 'cliente' in data:
        campos.append("cliente=%s")
        valores.append(str(data.get('cliente') or '').strip())
    if 'total' in data:
        campos.append("total=%s")
        valores.append(float(data.get('total') or 0))
    if 'fecha' in data:
        campos.append("fecha=%s")
        valores.append(data.get('fecha') or None)
    if 'orden_manual' in data:
        campos.append("orden_manual=%s")
        valores.append(data.get('orden_manual'))
    if not campos:
        raise HTTPException(status_code=400, detail="Nada que actualizar")
    db = get_db_connection()
    cursor = db.cursor()
    try:
        cursor.execute("ALTER TABLE facturas_pago ADD COLUMN orden_manual INT NULL")
    except Exception:
        pass
    cursor.execute("SELECT id FROM facturas_pago WHERE id=%s", (factura_id,))
    if not cursor.fetchone():
        cursor.close()
        db.close()
        raise HTTPException(status_code=404, detail="Factura no encontrada")
    valores.append(factura_id)
    cursor.execute(f"UPDATE facturas_pago SET {', '.join(campos)} WHERE id=%s", valores)
    db.commit()
    cursor.close()
    db.close()
    return {"message": "Campos actualizados", "id": factura_id}

@app.put("/facturas-pago/{factura_id}/validado")
def validar_factura_pago(factura_id: int, data: dict = Body(...)):
    validado = _CODIGO_POR_ESTADO_VALIDACION.get(data.get('estado'), 1 if data.get('validado') else 0)
    db = get_db_connection()
    cursor = db.cursor()
    try:
        cursor.execute("ALTER TABLE facturas_pago ADD COLUMN validado TINYINT(1) NOT NULL DEFAULT 0")
        db.commit()
    except Exception:
        pass
    cursor.execute("UPDATE facturas_pago SET validado=%s WHERE id=%s", (validado, factura_id))
    db.commit()
    affected = cursor.rowcount
    cursor.close()
    db.close()
    if affected == 0:
        raise HTTPException(status_code=404, detail="Factura no encontrada")
    return {"message": "Validado actualizado", "id": factura_id, "validado": bool(validado)}

@app.put("/facturas-pago/{factura_id}/pagado")
def actualizar_pagado_factura(factura_id: int, data: dict = Body(...)):
    pagado = bool(data.get('pagado'))
    db = get_db_connection()
    cursor = db.cursor()
    try:
        cursor.execute("ALTER TABLE facturas_pago ADD COLUMN pagado TINYINT(1) NOT NULL DEFAULT 0")
        db.commit()
    except Exception:
        pass
    cursor.execute("UPDATE facturas_pago SET pagado=%s WHERE id=%s", (int(pagado), factura_id))
    db.commit()
    affected = cursor.rowcount
    cursor.close()
    db.close()
    if affected == 0:
        raise HTTPException(status_code=404, detail="Factura no encontrada")
    return {"message": "Estatus de pago actualizado", "id": factura_id, "pagado": pagado}

@app.put("/facturas-pago/{factura_id}/observaciones")
def actualizar_observaciones_factura(factura_id: int, data: dict = Body(...)):
    observaciones = data.get('observaciones', '')
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute("UPDATE facturas_pago SET observaciones=%s WHERE id=%s", (observaciones or None, factura_id))
    db.commit()
    affected = cursor.rowcount
    cursor.close()
    db.close()
    if affected == 0:
        raise HTTPException(status_code=404, detail="Factura no encontrada")
    return {"message": "Observaciones actualizadas", "id": factura_id}

@app.put("/facturas-pago/{factura_id}/datos-pago")
def actualizar_datos_pago_factura(factura_id: int, data: dict = Body(...)):
    db = get_db_connection()
    cursor = db.cursor()
    for _col_sql in (
        "ALTER TABLE facturas_pago ADD COLUMN metodo_pago VARCHAR(5) NULL",
        "ALTER TABLE facturas_pago ADD COLUMN forma_pago VARCHAR(5) NULL",
        "ALTER TABLE facturas_pago ADD COLUMN notas_extra TEXT NULL",
    ):
        try:
            cursor.execute(_col_sql)
        except Exception:
            pass
    cursor.execute(
        "UPDATE facturas_pago SET metodo_pago=%s, forma_pago=%s, notas_extra=%s WHERE id=%s",
        (data.get('metodo_pago') or None, data.get('forma_pago') or None, data.get('notas_extra') or None, factura_id)
    )
    db.commit()
    affected = cursor.rowcount
    cursor.close()
    db.close()
    if affected == 0:
        raise HTTPException(status_code=404, detail="Factura no encontrada")
    return {"message": "Datos de pago actualizados", "id": factura_id}

@app.delete("/facturas-pago/{factura_id}")
def eliminar_factura_pago(factura_id: int):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    # Una factura ya Timbrada es un CFDI real ante el SAT — borrar el
    # registro local lo dejaría sin rastro. Solo se puede cancelar (endpoint
    # /cancelar), nunca eliminar.
    cursor.execute("SELECT status FROM facturas_pago WHERE id=%s", (factura_id,))
    factura = cursor.fetchone()
    if not factura:
        cursor.close(); db.close()
        raise HTTPException(status_code=404, detail="Factura no encontrada")
    if factura.get('status') == 'Timbrado':
        cursor.close(); db.close()
        raise HTTPException(status_code=400, detail="No se puede eliminar una factura ya timbrada — usa /cancelar en su lugar")
    cursor.execute("SELECT COUNT(*) AS n FROM ingreso_banco_notas WHERE factura_id=%s", (factura_id,))
    n_ingresos = cursor.fetchone()['n']
    if n_ingresos:
        cursor.close(); db.close()
        raise HTTPException(
            status_code=400,
            detail=f"Esta factura tiene {n_ingresos} ingreso(s) bancario(s) ligado(s). Desvincúlalos antes de eliminar la factura."
        )
    cursor2 = db.cursor()
    cursor2.execute("DELETE FROM facturas_pago WHERE id=%s", (factura_id,))
    db.commit()
    cursor2.close()
    cursor.close()
    db.close()
    return {"message": "Factura eliminada"}

@app.post("/facturas-pago/marcar-pagadas-con-comprobante")
def marcar_pagadas_con_comprobante():
    """Acción de un solo uso: marca pagado=1 en toda factura/prefactura que
    ya tenga al menos un comprobante cargado y todavía no esté marcada como
    pagada — para ponerse al día de una sola vez con el backlog que se fue
    acumulando antes de que se cargara el comprobante en el momento. No toca
    facturas Canceladas (no tiene sentido marcarlas pagadas) ni las que ya
    estaban en pagado=1. Botón correspondiente en Facturacion.vue: quitar
    después de usarlo una vez, no es parte del flujo normal."""
    db = _get_db()
    cursor = db.cursor(dictionary=True)
    cursor.execute(
        "SELECT id, comprobantes FROM facturas_pago "
        "WHERE pagado=0 AND status<>'Cancelado' AND comprobantes IS NOT NULL AND comprobantes<>'[]'"
    )
    candidatas = cursor.fetchall()
    cursor.close()
    db.close()

    ids_a_marcar = []
    for f in candidatas:
        comprobantes = f.get('comprobantes')
        if isinstance(comprobantes, str):
            try:
                comprobantes = json.loads(comprobantes)
            except Exception:
                comprobantes = []
        if comprobantes:
            ids_a_marcar.append(f['id'])

    if not ids_a_marcar:
        return {"message": "Nada que marcar", "marcadas": 0}

    db = _get_db()
    cursor = db.cursor()
    placeholders = ','.join(['%s'] * len(ids_a_marcar))
    cursor.execute(f"UPDATE facturas_pago SET pagado=1 WHERE id IN ({placeholders})", tuple(ids_a_marcar))
    db.commit()
    cursor.close()
    db.close()

    return {"message": "Facturas marcadas como pagadas", "marcadas": len(ids_a_marcar), "ids": ids_a_marcar}


@app.post("/facturas-pago/limpiar-comprobantes-duplicados")
def limpiar_comprobantes_duplicados():
    """Repara el efecto de la duplicación de comprobantes que traían las
    facturas ya sincronizadas antes del fix en _fusionar_comprobantes_de_reportes
    (ver ese comentario): mismo archivo copiado dos veces bajo dos nombres
    distintos (uno prefijado con el folio, otro suelto). Detecta duplicados
    por contenido real (hash), no por nombre — no se puede confiar en el
    nombre porque es justo lo que causó el problema. Conserva un solo
    archivo físico por contenido único y borra los sobrantes."""
    import hashlib

    db = _get_db()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT id, comprobantes FROM facturas_pago WHERE comprobantes IS NOT NULL AND comprobantes<>'[]'")
    facturas = cursor.fetchall()
    cursor.close()
    db.close()

    facturas_afectadas = 0
    archivos_eliminados = 0

    for factura in facturas:
        comprobantes = factura.get('comprobantes')
        if isinstance(comprobantes, str):
            try:
                comprobantes = json.loads(comprobantes)
            except Exception:
                comprobantes = []
        comprobantes = comprobantes or []
        if len(comprobantes) < 2:
            continue

        vistos_hash = set()
        conservados = []
        eliminados_de_esta = 0
        for path in comprobantes:
            if not path or not os.path.exists(path):
                continue
            try:
                with open(path, 'rb') as f:
                    h = hashlib.md5(f.read()).hexdigest()
            except Exception:
                conservados.append(path)
                continue
            if h in vistos_hash:
                try:
                    os.remove(path)
                except Exception:
                    pass
                eliminados_de_esta += 1
                continue
            vistos_hash.add(h)
            conservados.append(path)

        if eliminados_de_esta:
            db2 = _get_db()
            cur2 = db2.cursor()
            cur2.execute("UPDATE facturas_pago SET comprobantes=%s WHERE id=%s", (json.dumps(conservados), factura['id']))
            db2.commit()
            cur2.close()
            db2.close()
            facturas_afectadas += 1
            archivos_eliminados += eliminados_de_esta

    return {
        "message": "Limpieza completada",
        "facturas_revisadas": len(facturas),
        "facturas_afectadas": facturas_afectadas,
        "archivos_duplicados_eliminados": archivos_eliminados,
    }


@app.post("/facturas-pago/sincronizar-comprobantes")
def sincronizar_comprobantes_todas():
    """Corre /sincronizar-comprobantes sobre todas las prefacturas (status
    'Pendiente timbre') de una sola vez — para ponerse al día con las que ya
    existían antes de que la fusión automática se activara. Timbrado/Cancelado
    quedan fuera: ya están cerradas, no tiene caso tocarlas."""
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT id, reporte_ids, comprobantes FROM facturas_pago WHERE status='Pendiente timbre'")
    facturas = cursor.fetchall()
    cursor.close()
    db.close()

    facturas_actualizadas = 0
    comprobantes_agregados = 0

    for factura in facturas:
        reporte_ids = factura.get('reporte_ids')
        if isinstance(reporte_ids, str):
            try:
                reporte_ids = json.loads(reporte_ids)
            except Exception:
                reporte_ids = []
        reporte_ids = reporte_ids or []
        if not reporte_ids:
            continue

        comprobantes_actuales = factura.get('comprobantes')
        if isinstance(comprobantes_actuales, str):
            try:
                comprobantes_actuales = json.loads(comprobantes_actuales)
            except Exception:
                comprobantes_actuales = []
        comprobantes_actuales = comprobantes_actuales or []

        comprobantes = _fusionar_comprobantes_de_reportes(factura['id'], reporte_ids, comprobantes_actuales)
        agregados = len(comprobantes) - len(comprobantes_actuales)
        if agregados > 0:
            db2 = get_db_connection()
            cur2 = db2.cursor()
            cur2.execute("UPDATE facturas_pago SET comprobantes=%s WHERE id=%s", (json.dumps(comprobantes), factura['id']))
            db2.commit()
            cur2.close()
            db2.close()
            facturas_actualizadas += 1
            comprobantes_agregados += agregados

    return {
        "message": "Sincronización masiva completada",
        "facturas_revisadas": len(facturas),
        "facturas_actualizadas": facturas_actualizadas,
        "comprobantes_agregados": comprobantes_agregados,
    }


@app.post("/facturas-pago/{factura_id}/sincronizar-comprobantes")
def sincronizar_comprobantes_factura(factura_id: int):
    """Copia a la factura los comprobantes de sus reportes de servicio
    ligados que todavía no se habían fusionado (facturas creadas antes de
    que esto existiera, o reportes a los que se les subió el comprobante
    después de ligarlos). Idempotente — no duplica lo que ya está."""
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT id, reporte_ids, comprobantes FROM facturas_pago WHERE id=%s", (factura_id,))
    factura = cursor.fetchone()
    cursor.close()
    db.close()
    if not factura:
        raise HTTPException(status_code=404, detail="Factura no encontrada")

    reporte_ids = factura.get('reporte_ids')
    if isinstance(reporte_ids, str):
        try:
            reporte_ids = json.loads(reporte_ids)
        except Exception:
            reporte_ids = []
    reporte_ids = reporte_ids or []

    comprobantes_actuales = factura.get('comprobantes')
    if isinstance(comprobantes_actuales, str):
        try:
            comprobantes_actuales = json.loads(comprobantes_actuales)
        except Exception:
            comprobantes_actuales = []
    comprobantes_actuales = comprobantes_actuales or []

    comprobantes = _fusionar_comprobantes_de_reportes(factura_id, reporte_ids, comprobantes_actuales)
    agregados = len(comprobantes) - len(comprobantes_actuales)

    if agregados > 0:
        db = get_db_connection()
        cursor = db.cursor()
        cursor.execute("UPDATE facturas_pago SET comprobantes=%s WHERE id=%s", (json.dumps(comprobantes), factura_id))
        db.commit()
        cursor.close()
        db.close()

    return {"message": "Sincronizado", "agregados": agregados, "comprobantes": comprobantes}


@app.post("/facturas-pago/{factura_id}/comprobante")
def subir_comprobante_factura(factura_id: int, archivo: UploadFile = File(...)):
    import shutil
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT id, comprobantes FROM facturas_pago WHERE id=%s", (factura_id,))
    row = cursor.fetchone()
    if not row:
        cursor.close()
        db.close()
        raise HTTPException(status_code=404, detail="Factura no encontrada")
    existentes = []
    if row.get('comprobantes'):
        try:
            existentes = json.loads(row['comprobantes']) if isinstance(row['comprobantes'], str) else row['comprobantes']
        except Exception:
            existentes = []
    base_dir = os.path.join("uploads", "pagos", "facturas", str(factura_id))
    os.makedirs(base_dir, exist_ok=True)
    filename = archivo.filename or "comprobante"
    filename = ''.join(c for c in filename if c.isalnum() or c in ('-', '_', '.', ' ')).strip()
    dest_path = os.path.join(base_dir, filename)
    base_name, ext = os.path.splitext(filename)
    counter = 1
    while os.path.exists(dest_path):
        dest_path = os.path.join(base_dir, f"{base_name}_{counter}{ext}")
        counter += 1
    with open(dest_path, "wb") as out:
        shutil.copyfileobj(archivo.file, out)
    rel_path = dest_path.replace("\\", "/")
    existentes.append(rel_path)
    cursor2 = db.cursor()
    cursor2.execute("UPDATE facturas_pago SET comprobantes=%s WHERE id=%s", (json.dumps(existentes), factura_id))
    db.commit()
    cursor2.close()
    cursor.close()
    db.close()
    return {"message": "Comprobante subido", "path": rel_path, "comprobantes": existentes}

@app.delete("/facturas-pago/{factura_id}/comprobante")
def eliminar_comprobante_factura(factura_id: int, data: dict = Body(...)):
    path = data.get('path', '').strip()
    if not path:
        raise HTTPException(status_code=400, detail="Se requiere 'path' del comprobante a eliminar")
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT id, comprobantes FROM facturas_pago WHERE id=%s", (factura_id,))
    row = cursor.fetchone()
    if not row:
        cursor.close()
        db.close()
        raise HTTPException(status_code=404, detail="Factura no encontrada")
    existentes = []
    if row.get('comprobantes'):
        try:
            existentes = json.loads(row['comprobantes']) if isinstance(row['comprobantes'], str) else row['comprobantes']
        except Exception:
            existentes = []
    if path not in existentes:
        cursor.close()
        db.close()
        raise HTTPException(status_code=404, detail="Comprobante no encontrado en la lista")
    existentes.remove(path)
    if os.path.exists(path):
        os.remove(path)
    cursor2 = db.cursor()
    cursor2.execute("UPDATE facturas_pago SET comprobantes=%s WHERE id=%s", (json.dumps(existentes), factura_id))
    db.commit()
    cursor2.close()
    cursor.close()
    db.close()
    return {"message": "Comprobante eliminado", "comprobantes": existentes}

@app.put("/facturas-pago/{factura_id}/agregar-reportes")
def agregar_reportes_factura(factura_id: int, data: dict = Body(...)):
    nuevos_ids = data.get('reporte_ids', [])
    if not nuevos_ids:
        raise HTTPException(status_code=400, detail="Se requiere 'reporte_ids'")
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT id, reporte_ids, status, comprobantes FROM facturas_pago WHERE id=%s", (factura_id,))
    factura = cursor.fetchone()
    if not factura:
        cursor.close(); db.close()
        raise HTTPException(status_code=404, detail="Factura no encontrada")
    if factura.get('status') in ('pagado', 'Timbrado', 'Cancelado'):
        cursor.close(); db.close()
        raise HTTPException(status_code=400, detail="No se puede modificar una factura en ese estado")
    existing_ids = []
    if factura.get('reporte_ids'):
        try:
            existing_ids = json.loads(factura['reporte_ids']) if isinstance(factura['reporte_ids'], str) else factura['reporte_ids']
        except Exception:
            existing_ids = []
    combined_ids = list(dict.fromkeys(existing_ids + nuevos_ids))
    new_ordenes = []
    new_total = 0.0
    if combined_ids:
        placeholders = ','.join(['%s'] * len(combined_ids))
        cursor.execute(f"SELECT id, folio, total FROM reportes_servicio WHERE id IN ({placeholders})", tuple(combined_ids))
        reportes = cursor.fetchall()
        new_ordenes = [r['folio'] for r in reportes if r.get('folio')]
        new_total = sum(float(r['total'] or 0) for r in reportes)

    comprobantes_actuales = factura.get('comprobantes')
    if isinstance(comprobantes_actuales, str):
        try:
            comprobantes_actuales = json.loads(comprobantes_actuales)
        except Exception:
            comprobantes_actuales = []
    comprobantes_actuales = comprobantes_actuales or []
    comprobantes = _fusionar_comprobantes_de_reportes(factura_id, nuevos_ids, comprobantes_actuales)

    cursor2 = db.cursor()
    cursor2.execute(
        "UPDATE facturas_pago SET reporte_ids=%s, ordenes=%s, total=%s, comprobantes=%s WHERE id=%s",
        (json.dumps(combined_ids), json.dumps(new_ordenes), new_total, json.dumps(comprobantes), factura_id)
    )
    db.commit()
    cursor2.close(); cursor.close(); db.close()
    return {"message": "Reportes agregados", "id": factura_id, "reporte_ids": combined_ids}

@app.put("/facturas-pago/{factura_id}/quitar-reportes")
def quitar_reportes_factura(factura_id: int, data: dict = Body(...)):
    ids_a_quitar = data.get('reporte_ids', [])
    if not ids_a_quitar:
        raise HTTPException(status_code=400, detail="Se requiere 'reporte_ids'")
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT id, reporte_ids, status FROM facturas_pago WHERE id=%s", (factura_id,))
    factura = cursor.fetchone()
    if not factura:
        cursor.close(); db.close()
        raise HTTPException(status_code=404, detail="Factura no encontrada")
    if factura.get('status') in ('pagado', 'Timbrado', 'Cancelado'):
        cursor.close(); db.close()
        raise HTTPException(status_code=400, detail="No se puede modificar una factura en ese estado")
    existing_ids = []
    if factura.get('reporte_ids'):
        try:
            existing_ids = json.loads(factura['reporte_ids']) if isinstance(factura['reporte_ids'], str) else factura['reporte_ids']
        except Exception:
            existing_ids = []
    quitar_set = set(ids_a_quitar)
    combined_ids = [rid for rid in existing_ids if rid not in quitar_set]
    new_ordenes = []
    new_total = 0.0
    if combined_ids:
        placeholders = ','.join(['%s'] * len(combined_ids))
        cursor.execute(f"SELECT id, folio, total FROM reportes_servicio WHERE id IN ({placeholders})", tuple(combined_ids))
        reportes = cursor.fetchall()
        new_ordenes = [r['folio'] for r in reportes if r.get('folio')]
        new_total = sum(float(r['total'] or 0) for r in reportes)
    cursor2 = db.cursor()
    cursor2.execute(
        "UPDATE facturas_pago SET reporte_ids=%s, ordenes=%s, total=%s WHERE id=%s",
        (json.dumps(combined_ids), json.dumps(new_ordenes), new_total, factura_id)
    )
    db.commit()
    cursor2.close(); cursor.close(); db.close()
    return {"message": "Reportes quitados", "id": factura_id, "reporte_ids": combined_ids}


# ═══════════════════════════════════════════════════════════════════════
# ══════════════════════════ RETIROS DE BANCO ═════════════════════════
# ═══════════════════════════════════════════════════════════════════════

@app.get("/retiros-banco")
def get_retiros_banco(banco: str = None, request: Request = None):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    if banco:
        cursor.execute("SELECT * FROM retiros_banco WHERE banco=%s ORDER BY id DESC", (banco,))
    else:
        cursor.execute("SELECT * FROM retiros_banco ORDER BY id DESC")
    rows = cursor.fetchall()
    for r in rows:
        for campo in ("creado_fecha", "aprobado_fecha"):
            if r.get(campo) and hasattr(r[campo], "isoformat"):
                r[campo] = r[campo].isoformat()
        r["comprobante_url"] = build_public_url(r.get("comprobante_path"), request)
        if r.get("monto") is not None:
            r["monto"] = float(r["monto"])
    cursor.close()
    db.close()
    return rows

@app.post("/retiros-banco")
def crear_retiro_banco(
    banco: str = Form(...),
    monto: float = Form(...),
    motivo: str = Form(None),
    fecha: str = Form(None),
    usuario: str = Form(None),
    archivo: UploadFile = File(...),
    current=Depends(get_current_user),
    request: Request = None
):
    import shutil
    if monto <= 0:
        raise HTTPException(status_code=400, detail="El monto debe ser mayor a 0")

    safe_banco = ''.join(c for c in banco if c.isalnum() or c in ('-', '_', ' ')).strip() or "SinBanco"
    base_dir = os.path.join("uploads", "retiros", safe_banco)
    os.makedirs(base_dir, exist_ok=True)
    filename = archivo.filename or "comprobante"
    filename = ''.join(c for c in filename if c.isalnum() or c in ('-', '_', '.', ' ')).strip()
    dest_path = os.path.join(base_dir, filename)
    base_name, ext = os.path.splitext(filename)
    counter = 1
    while os.path.exists(dest_path):
        dest_path = os.path.join(base_dir, f"{base_name}_{counter}{ext}")
        counter += 1
    with open(dest_path, "wb") as out:
        shutil.copyfileobj(archivo.file, out)
    rel_path = dest_path.replace("\\", "/")

    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute(
        """INSERT INTO retiros_banco (banco, monto, motivo, usuario, comprobante_path, estatus, creado_por, creado_fecha)
           VALUES (%s, %s, %s, %s, %s, 'pendiente', %s, %s)""",
        (banco, monto, motivo or None, usuario or None, rel_path, current.get("username"), fecha or datetime.now())
    )
    db.commit()
    new_id = cursor.lastrowid
    cursor.close()
    db.close()
    return {
        "message": "Retiro registrado",
        "id": new_id,
        "comprobante_path": rel_path,
        "comprobante_url": build_public_url(rel_path, request),
        "estatus": "pendiente"
    }

@app.get("/pagos-nota")
def get_pagos_nota_todos(request: Request = None):
    """Todos los pagos adicionales, con cliente/usuario/imeis de su nota —
    usado por la tabla unificada de Bancos para reflejar cada pago en su
    propio banco con los mismos datos que la fila de la nota."""
    notas_por_id = {n["id"]: n for n in get_notas_pago()}

    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT * FROM pagos_nota ORDER BY id DESC")
    rows = cursor.fetchall()
    for r in rows:
        if r.get("creado_fecha") and hasattr(r["creado_fecha"], "isoformat"):
            r["creado_fecha"] = r["creado_fecha"].isoformat()
        r["comprobante_url"] = build_public_url(r.get("comprobante_path"), request)
        if r.get("monto") is not None:
            r["monto"] = float(r["monto"])
        nota = notas_por_id.get(r.get("nota_id")) or {}
        r["nota_cliente"] = nota.get("cliente") or ""
        r["nota_usuario"] = nota.get("usuario") or ""
        r["nota_imeis"] = nota.get("imeis") or []
    cursor.close()
    db.close()
    return rows

@app.get("/notas-pago/{nota_id}/pagos")
def get_pagos_nota(nota_id: int, request: Request = None):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT * FROM pagos_nota WHERE nota_id=%s ORDER BY id DESC", (nota_id,))
    rows = cursor.fetchall()
    for r in rows:
        if r.get("creado_fecha") and hasattr(r["creado_fecha"], "isoformat"):
            r["creado_fecha"] = r["creado_fecha"].isoformat()
        r["comprobante_url"] = build_public_url(r.get("comprobante_path"), request)
        if r.get("monto") is not None:
            r["monto"] = float(r["monto"])
    cursor.close()
    db.close()
    return rows

@app.post("/notas-pago/{nota_id}/pagos")
def crear_pago_nota(
    nota_id: int,
    banco: str = Form(...),
    monto: float = Form(...),
    comprobante: UploadFile = File(None),
    current=Depends(get_current_user),
    request: Request = None
):
    import shutil
    if monto <= 0:
        raise HTTPException(status_code=400, detail="El monto debe ser mayor a 0")

    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute("SELECT id FROM notas_pago WHERE id=%s", (nota_id,))
    if not cursor.fetchone():
        cursor.close(); db.close()
        raise HTTPException(status_code=404, detail="Nota no encontrada")

    rel_path = None
    if comprobante is not None and comprobante.filename:
        safe_banco = ''.join(c for c in banco if c.isalnum() or c in ('-', '_', ' ')).strip() or "SinBanco"
        base_dir = os.path.join("uploads", "notas", str(nota_id), "pagos", safe_banco)
        os.makedirs(base_dir, exist_ok=True)
        filename = ''.join(c for c in comprobante.filename if c.isalnum() or c in ('-', '_', '.', ' ')).strip() or "comprobante"
        dest_path = os.path.join(base_dir, filename)
        base_name, ext = os.path.splitext(filename)
        counter = 1
        while os.path.exists(dest_path):
            dest_path = os.path.join(base_dir, f"{base_name}_{counter}{ext}")
            counter += 1
        with open(dest_path, "wb") as out:
            shutil.copyfileobj(comprobante.file, out)
        rel_path = dest_path.replace("\\", "/")

    cursor.execute(
        """INSERT INTO pagos_nota (nota_id, banco, monto, comprobante_path, creado_por, creado_fecha)
           VALUES (%s, %s, %s, %s, %s, NOW())""",
        (nota_id, banco, monto, rel_path, current.get("username"))
    )
    db.commit()
    new_id = cursor.lastrowid
    cursor.close()
    db.close()
    return {
        "message": "Pago registrado",
        "id": new_id,
        "comprobante_path": rel_path,
        "comprobante_url": build_public_url(rel_path, request),
    }

@app.post("/notas-pago/{nota_id}/pagos/desde-comprobante")
def crear_pago_nota_desde_comprobante(nota_id: int, data: dict = Body(...), request: Request = None):
    """Convierte un comprobante YA cargado en la nota (misma lista que
    'Comprobantes de pago') en un pago adicional a otro banco, sin volver a
    subir el archivo — solo lo mueve de la lista de comprobantes de la nota
    a pagos_nota, reusando el mismo comprobante_path."""
    path = (data.get('path') or '').strip()
    banco = (data.get('banco') or '').strip()
    monto = data.get('monto')
    if not path or not banco or not monto or float(monto) <= 0:
        raise HTTPException(status_code=400, detail="Se requiere 'path', 'banco' y 'monto' (> 0)")

    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT id, comprobantes FROM notas_pago WHERE id=%s", (nota_id,))
    row = cursor.fetchone()
    if not row:
        cursor.close(); db.close()
        raise HTTPException(status_code=404, detail="Nota no encontrada")
    existentes = []
    if row.get('comprobantes'):
        try:
            existentes = json.loads(row['comprobantes']) if isinstance(row['comprobantes'], str) else row['comprobantes']
        except Exception:
            existentes = []
    if path not in existentes:
        cursor.close(); db.close()
        raise HTTPException(status_code=404, detail="Comprobante no encontrado en la lista de la nota")
    existentes.remove(path)

    cursor2 = db.cursor()
    cursor2.execute("UPDATE notas_pago SET comprobantes=%s WHERE id=%s", (json.dumps(existentes), nota_id))
    cursor2.execute(
        """INSERT INTO pagos_nota (nota_id, banco, monto, comprobante_path, creado_fecha)
           VALUES (%s, %s, %s, %s, NOW())""",
        (nota_id, banco, float(monto), path)
    )
    db.commit()
    new_id = cursor2.lastrowid
    cursor2.close(); cursor.close(); db.close()
    return {
        "message": "Comprobante asignado como pago adicional",
        "id": new_id,
        "comprobantes": existentes,
        "comprobante_url": build_public_url(path, request),
    }

@app.put("/notas-pago/{nota_id}/pagos/{pago_id}/validado")
def validar_pago_nota(nota_id: int, pago_id: int, data: dict = Body(...)):
    validado = _CODIGO_POR_ESTADO_VALIDACION.get(data.get('estado'), 1 if data.get('validado') else 0)
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute("UPDATE pagos_nota SET validado=%s WHERE id=%s AND nota_id=%s", (validado, pago_id, nota_id))
    db.commit()
    affected = cursor.rowcount
    cursor.close()
    db.close()
    if affected == 0:
        raise HTTPException(status_code=404, detail="Pago no encontrado")
    return {"message": "Validado actualizado", "id": pago_id, "validado": bool(validado)}

@app.delete("/notas-pago/{nota_id}/pagos/{pago_id}")
def eliminar_pago_nota(nota_id: int, pago_id: int, current=Depends(get_current_user)):
    """Desvincula el pago de la nota (no lo borra): queda 'suelto'
    (nota_id=NULL) para poder revincularlo después a la nota correcta. El
    saldo de la nota se recalcula solo porque _saldo_pendiente_nota suma
    pagos_nota por nota_id."""
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute(
        """UPDATE pagos_nota
           SET nota_id_original=nota_id, nota_id=NULL,
               desvinculado_por=%s, desvinculado_fecha=NOW()
           WHERE id=%s AND nota_id=%s""",
        (current.get("username"), pago_id, nota_id)
    )
    db.commit()
    affected = cursor.rowcount
    cursor.close()
    db.close()
    if affected == 0:
        raise HTTPException(status_code=404, detail="Pago no encontrado")
    return {"message": "Pago desvinculado de la nota"}


@app.get("/pagos-nota/sueltos")
def listar_pagos_nota_sueltos():
    """Pagos desvinculados de su nota (nota_id=NULL), pendientes de
    revincular a la nota correcta."""
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute(
        "SELECT * FROM pagos_nota WHERE nota_id IS NULL ORDER BY desvinculado_fecha DESC"
    )
    rows = cursor.fetchall()
    cursor.close()
    db.close()
    return rows


@app.put("/notas-pago/{nota_id}/pagos/{pago_id}/vincular")
def vincular_pago_nota(nota_id: int, pago_id: int, current=Depends(get_current_user)):
    """Revincula un pago suelto (desvinculado antes) a esta nota."""
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute("SELECT id FROM notas_pago WHERE id=%s", (nota_id,))
    if not cursor.fetchone():
        cursor.close(); db.close()
        raise HTTPException(status_code=404, detail="Nota no encontrada")
    cursor.execute(
        """UPDATE pagos_nota
           SET nota_id=%s, nota_id_original=NULL,
               desvinculado_por=NULL, desvinculado_fecha=NULL
           WHERE id=%s AND nota_id IS NULL""",
        (nota_id, pago_id)
    )
    db.commit()
    affected = cursor.rowcount
    cursor.close()
    db.close()
    if affected == 0:
        raise HTTPException(status_code=404, detail="Pago no encontrado o ya está vinculado a otra nota")
    return {"message": "Pago vinculado a la nota", "id": pago_id, "nota_id": nota_id}


# ── Ingresos bancarios (comprobante primero) ──────────────────────────────
# Diferencia (en pesos) entre lo aplicado a una nota y su saldo pendiente que
# se tolera sin pedir justificación — cubre solo redondeo de centavos del
# banco, no diferencias reales. Fuera de este rango, asignar-nota exige el
# campo `justificacion` y marca requiere_justificacion=1 en el link (eso es
# lo que pinta el ⚠️ en DetalleBanco.vue y DetallePago.vue).
TOLERANCIA_CONCILIACION_PAGOS = 1.00


def _saldo_pendiente_nota(cursor, nota_id: int) -> float:
    """Total de la nota menos lo ya cubierto por pagos_nota + ingreso_banco_notas.
    `cursor` debe ser un cursor plano (no dictionary=True)."""
    cursor.execute("SELECT total FROM notas_pago WHERE id=%s", (nota_id,))
    row = cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Nota no encontrada")
    total = float(row[0])
    cursor.execute("SELECT COALESCE(SUM(monto),0) FROM pagos_nota WHERE nota_id=%s", (nota_id,))
    cubierto = float(cursor.fetchone()[0])
    cursor.execute("SELECT COALESCE(SUM(monto_aplicado),0) FROM ingreso_banco_notas WHERE nota_id=%s", (nota_id,))
    cubierto += float(cursor.fetchone()[0])
    return total - cubierto


def _saldo_pendiente_factura(cursor, factura_id: int) -> float:
    """Total de la factura menos lo cubierto por complementos PPD timbrados +
    ingreso_banco_notas ligados a la factura. `cursor` plano (no dictionary)."""
    cursor.execute("SELECT total FROM facturas_pago WHERE id=%s", (factura_id,))
    row = cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Factura no encontrada")
    total = float(row[0])
    cursor.execute(
        "SELECT COALESCE(SUM(monto),0) FROM pagos_ppd WHERE factura_id=%s AND status='Timbrado'",
        (factura_id,)
    )
    cubierto = float(cursor.fetchone()[0])
    cursor.execute("SELECT COALESCE(SUM(monto_aplicado),0) FROM ingreso_banco_notas WHERE factura_id=%s", (factura_id,))
    cubierto += float(cursor.fetchone()[0])
    return total - cubierto


def _conciliar_ingreso(cursor, ingreso_id: int, saldo_pendiente: float,
                       monto_aplicado: float, conceptos: list):
    """Lógica común de conciliación ingreso↔(nota|factura). Devuelve
    (diferencia, requiere_justificacion, conceptos_finales, marcar_pagada) o
    lanza HTTPException 400. `cursor` es dictionary=True. No inserta nada."""
    cursor.execute("SELECT monto, validado FROM ingresos_banco WHERE id=%s", (ingreso_id,))
    ingreso = cursor.fetchone()
    if not ingreso:
        raise HTTPException(status_code=404, detail="Ingreso no encontrado")
    if int(ingreso['validado'] or 0) == 2:
        raise HTTPException(status_code=400, detail="El ingreso fue rechazado; no se puede ligar")
    cursor.execute(
        "SELECT COALESCE(SUM(monto_aplicado),0) AS s FROM ingreso_banco_notas WHERE ingreso_id=%s",
        (ingreso_id,)
    )
    ya_aplicado = float(cursor.fetchone()['s'])
    disponible = float(ingreso['monto']) - ya_aplicado
    if monto_aplicado > disponible + TOLERANCIA_CONCILIACION_PAGOS:
        raise HTTPException(status_code=400, detail=f"El ingreso solo tiene ${disponible:.2f} disponibles")

    diferencia = round(monto_aplicado - saldo_pendiente, 2)
    cubierto_exacto = abs(diferencia) <= TOLERANCIA_CONCILIACION_PAGOS
    es_overpay = diferencia > TOLERANCIA_CONCILIACION_PAGOS

    conceptos_limpios = []
    for c in (conceptos or []):
        texto = str(c.get('concepto') or '').strip()
        monto_c = float(c.get('monto') or 0)
        if not texto or monto_c <= 0:
            continue
        conceptos_limpios.append((texto, round(monto_c, 2)))
    suma_conceptos = round(sum(m for _, m in conceptos_limpios), 2)
    conceptos_cuadran = conceptos_limpios and abs(suma_conceptos - abs(diferencia)) <= TOLERANCIA_CONCILIACION_PAGOS

    if cubierto_exacto:
        return diferencia, False, [], True
    if es_overpay:
        if not conceptos_cuadran:
            raise HTTPException(
                status_code=400,
                detail=f"El pago excede el saldo (diferencia: ${diferencia:.2f}). "
                       f"Agrega conceptos que sumen ${abs(diferencia):.2f}."
            )
        return diferencia, True, conceptos_limpios, True
    # underpay: conceptos opcionales
    if conceptos_limpios and not conceptos_cuadran:
        raise HTTPException(
            status_code=400,
            detail=f"Los conceptos no cuadran con el faltante (${abs(diferencia):.2f}). "
                   f"Complétalos o bórralos para dejarlo como pago parcial."
        )
    if conceptos_cuadran:
        return diferencia, True, conceptos_limpios, True
    return diferencia, False, [], False


def _conceptos_por_link(cursor, link_ids):
    """Agrupa ingreso_banco_notas_conceptos por link_id. `cursor` debe ser
    dictionary=True."""
    if not link_ids:
        return {}
    formato = ','.join(['%s'] * len(link_ids))
    cursor.execute(
        f"SELECT * FROM ingreso_banco_notas_conceptos WHERE link_id IN ({formato}) ORDER BY id",
        link_ids
    )
    out = {}
    for c in cursor.fetchall():
        c['monto'] = float(c['monto'])
        out.setdefault(c['link_id'], []).append(c)
    return out


@app.get("/ingresos-banco")
def get_ingresos_banco(request: Request = None):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT * FROM ingresos_banco ORDER BY creado_fecha DESC")
    ingresos = cursor.fetchall()
    links_por_ingreso = {}
    if ingresos:
        ids = [i['id'] for i in ingresos]
        formato = ','.join(['%s'] * len(ids))
        cursor.execute(
            f"""SELECT ibn.*, n.cliente AS nota_cliente, f.cliente AS factura_cliente
                FROM ingreso_banco_notas ibn
                LEFT JOIN notas_pago n ON n.id = ibn.nota_id
                LEFT JOIN facturas_pago f ON f.id = ibn.factura_id
                WHERE ibn.ingreso_id IN ({formato})""",
            ids
        )
        for l in cursor.fetchall():
            links_por_ingreso.setdefault(l['ingreso_id'], []).append(l)
    todos_los_links = [l for links in links_por_ingreso.values() for l in links]
    conceptos_por_link = _conceptos_por_link(cursor, [l['id'] for l in todos_los_links])
    for i in ingresos:
        i['imeis'] = json.loads(i['imeis']) if isinstance(i['imeis'], str) else (i['imeis'] or [])
        i['comprobante_url'] = build_public_url(i.get('comprobante_path'), request)
        if i.get('fecha_transaccion') and hasattr(i['fecha_transaccion'], 'isoformat'):
            i['fecha_transaccion'] = i['fecha_transaccion'].isoformat()
        if i.get('fecha_transaccion_real') and hasattr(i['fecha_transaccion_real'], 'isoformat'):
            i['fecha_transaccion_real'] = i['fecha_transaccion_real'].isoformat()
        if i.get('creado_fecha') and hasattr(i['creado_fecha'], 'isoformat'):
            i['creado_fecha'] = i['creado_fecha'].isoformat()
        links = links_por_ingreso.get(i['id'], [])
        for l in links:
            if l.get('creado_fecha') and hasattr(l['creado_fecha'], 'isoformat'):
                l['creado_fecha'] = l['creado_fecha'].isoformat()
            l['monto_aplicado'] = float(l['monto_aplicado'])
            l['diferencia'] = float(l['diferencia'])
            l['conceptos'] = conceptos_por_link.get(l['id'], [])
        i['links'] = links
        i['monto'] = float(i['monto'])
        i['monto_aplicado_total'] = sum(l['monto_aplicado'] for l in links)
        i['monto_disponible'] = i['monto'] - i['monto_aplicado_total']
        i['tiene_justificacion'] = any(l.get('requiere_justificacion') for l in links)
        i['estado_asignacion'] = (
            'asignado' if links and i['monto_disponible'] <= TOLERANCIA_CONCILIACION_PAGOS
            else ('parcial' if links else 'sin_asignar')
        )
    cursor.close()
    db.close()
    return ingresos


@app.post("/ingresos-banco")
def crear_ingreso_banco(
    banco: str = Form(...),
    monto: float = Form(...),
    imeis: str = Form(""),
    fecha_transaccion: str = Form(...),
    fecha_transaccion_real: str = Form(""),
    usuario: str = Form(""),
    cuenta_origen: str = Form(""),
    referencia_comprobante: str = Form(""),
    clave_rastreo: str = Form(""),
    comprobante: UploadFile = File(...),
    current=Depends(get_current_user_or_service),
    request: Request = None,
):
    """Comprobante-primero: se sube antes de saber a qué nota corresponde.
    Se liga después con POST /ingresos-banco/{id}/asignar-nota."""
    import shutil
    if monto <= 0:
        raise HTTPException(status_code=400, detail="El monto debe ser mayor a 0")
    lista_imeis = [x.strip() for x in imeis.replace(';', ',').split(',') if x.strip()]
    if not (cuenta_origen.strip() or referencia_comprobante.strip() or clave_rastreo.strip()):
        raise HTTPException(
            status_code=400,
            detail="Se requiere al menos uno: cuenta origen, referencia de comprobante o clave de rastreo"
        )
    if not comprobante or not comprobante.filename:
        raise HTTPException(status_code=400, detail="Se requiere el comprobante (imagen o PDF)")

    safe_banco = ''.join(c for c in banco if c.isalnum() or c in ('-', '_', ' ')).strip() or "SinBanco"
    base_dir = os.path.join("uploads", "ingresos_banco", safe_banco)
    os.makedirs(base_dir, exist_ok=True)
    filename = ''.join(c for c in comprobante.filename if c.isalnum() or c in ('-', '_', '.', ' ')).strip() or "comprobante"
    dest_path = os.path.join(base_dir, filename)
    base_name, ext = os.path.splitext(filename)
    counter = 1
    while os.path.exists(dest_path):
        dest_path = os.path.join(base_dir, f"{base_name}_{counter}{ext}")
        counter += 1
    with open(dest_path, "wb") as out:
        shutil.copyfileobj(comprobante.file, out)
    rel_path = dest_path.replace("\\", "/")

    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute(
        """INSERT INTO ingresos_banco
           (banco, monto, imeis, fecha_transaccion, fecha_transaccion_real, usuario, cuenta_origen,
            referencia_comprobante, clave_rastreo, comprobante_path, creado_por)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (banco, monto, json.dumps(lista_imeis), fecha_transaccion,
         fecha_transaccion_real or None, usuario or None,
         cuenta_origen or None, referencia_comprobante or None, clave_rastreo or None,
         rel_path, current.get("username"))
    )
    db.commit()
    new_id = cursor.lastrowid
    cursor.close()
    db.close()
    return {
        "message": "Ingreso registrado",
        "id": new_id,
        "comprobante_path": rel_path,
        "comprobante_url": build_public_url(rel_path, request),
    }


@app.put("/ingresos-banco/{ingreso_id}")
def editar_ingreso_banco(ingreso_id: int, data: dict = Body(...)):
    """Edición libre salvo `monto`: no se puede bajar por debajo de lo ya
    aplicado a notas (rompería la conciliación de los links existentes) —
    el front debe desligar primero si necesita corregir el monto."""
    campos_validos = {
        'banco', 'monto', 'imeis', 'fecha_transaccion', 'fecha_transaccion_real', 'usuario',
        'cuenta_origen', 'referencia_comprobante', 'clave_rastreo', 'validado', 'orden_manual'
    }
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT id FROM ingresos_banco WHERE id=%s", (ingreso_id,))
    if not cursor.fetchone():
        cursor.close(); db.close()
        raise HTTPException(status_code=404, detail="Ingreso no encontrado")

    if 'monto' in data:
        cursor.execute(
            "SELECT COALESCE(SUM(monto_aplicado),0) AS s FROM ingreso_banco_notas WHERE ingreso_id=%s",
            (ingreso_id,)
        )
        aplicado = float(cursor.fetchone()['s'])
        if float(data['monto']) < aplicado:
            cursor.close(); db.close()
            raise HTTPException(
                status_code=400,
                detail=f"El monto no puede ser menor a lo ya aplicado a notas (${aplicado:.2f}). Desliga primero."
            )

    campos, valores = [], []
    for k, v in data.items():
        if k not in campos_validos:
            continue
        if k == 'imeis' and isinstance(v, list):
            v = json.dumps(v)
        campos.append(f"{k}=%s")
        valores.append(v)
    if not campos:
        cursor.close(); db.close()
        raise HTTPException(status_code=400, detail="Nada que actualizar")
    valores.append(ingreso_id)
    cursor2 = db.cursor()
    cursor2.execute(f"UPDATE ingresos_banco SET {', '.join(campos)} WHERE id=%s", valores)
    # Rechazado (2) = pago inválido: se desliga de todo documento.
    if 'validado' in data and int(data['validado'] or 0) == 2:
        cursor2.execute("SELECT id FROM ingreso_banco_notas WHERE ingreso_id=%s", (ingreso_id,))
        for (link_id,) in cursor2.fetchall():
            _desligar_link(cursor2, link_id)
    db.commit()
    cursor2.close(); cursor.close(); db.close()
    return {"message": "Ingreso actualizado", "id": ingreso_id}


@app.delete("/ingresos-banco/{ingreso_id}")
def eliminar_ingreso_banco(ingreso_id: int, forzar: bool = False):
    """Si tiene notas ligadas, exige `forzar=true` (borra también los links,
    liberando saldo en esas notas) — evita borrar por accidente algo ya
    conciliado. El front debe pedir confirmación explícita antes de mandar
    forzar=true."""
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT comprobante_path FROM ingresos_banco WHERE id=%s", (ingreso_id,))
    row = cursor.fetchone()
    if not row:
        cursor.close(); db.close()
        raise HTTPException(status_code=404, detail="Ingreso no encontrado")

    cursor.execute("SELECT nota_id, factura_id FROM ingreso_banco_notas WHERE ingreso_id=%s", (ingreso_id,))
    links = cursor.fetchall()
    if links and not forzar:
        cursor.close(); db.close()
        refs = ', '.join(
            f"nota {l['nota_id']}" if l.get('nota_id') else f"factura {l['factura_id']}"
            for l in links
        )
        raise HTTPException(
            status_code=400,
            detail=f"Ligado a {refs}. Desliga primero o reenvía con forzar=true."
        )

    cursor2 = db.cursor()
    cursor2.execute("DELETE FROM ingreso_banco_notas WHERE ingreso_id=%s", (ingreso_id,))
    cursor2.execute("DELETE FROM ingresos_banco WHERE id=%s", (ingreso_id,))
    db.commit()
    cursor2.close(); cursor.close(); db.close()

    path = row.get('comprobante_path')
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except Exception:
            pass
    return {"message": "Ingreso eliminado"}


@app.post("/ingresos-banco/{ingreso_id}/asignar-nota")
def asignar_ingreso_a_nota(ingreso_id: int, data: dict = Body(...), current=Depends(get_current_user_or_service)):
    """Liga (total o parcialmente) un ingreso bancario a una nota y concilia.
    El status 'pagado' de la nota se decide solo, no hay checkbox manual:

    diferencia = monto_aplicado - saldo_pendiente_nota.
      - cuadra exacto (|diferencia| <= tolerancia): nota queda pagada, sin
        conceptos.
      - overpay (diferencia > 0): aplicar de más A ESTA nota es siempre
        deliberado — exige `conceptos` que sumen exacto el excedente, nota
        queda pagada.
      - underpay (diferencia < 0): `conceptos` es OPCIONAL.
          * vacíos → pago parcial, la nota sigue abierta para completarse
            después con otro ingreso/pago.
          * con conceptos que sumen exacto el faltante → se está cerrando
            la nota aceptando el faltante (p.ej. descuento), queda pagada.
    `conceptos` es una lista de {concepto, monto>0} — ver
    ingreso_banco_notas_conceptos."""
    nota_id = data.get('nota_id')
    monto_aplicado = data.get('monto_aplicado')
    conceptos = data.get('conceptos') or []
    if not nota_id or monto_aplicado is None or float(monto_aplicado) <= 0:
        raise HTTPException(status_code=400, detail="Se requiere 'nota_id' y 'monto_aplicado' (> 0)")
    monto_aplicado = float(monto_aplicado)

    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    plain = db.cursor()
    try:
        saldo_pendiente = _saldo_pendiente_nota(plain, nota_id)
        diferencia, requiere_justificacion, conceptos_finales, marcar_pagada = _conciliar_ingreso(
            cursor, ingreso_id, saldo_pendiente, monto_aplicado, conceptos
        )
        plain.execute(
            """INSERT INTO ingreso_banco_notas
               (ingreso_id, nota_id, monto_aplicado, diferencia, requiere_justificacion, creado_por)
               VALUES (%s,%s,%s,%s,%s,%s)""",
            (ingreso_id, nota_id, monto_aplicado, diferencia, int(requiere_justificacion), current.get("username"))
        )
        new_id = plain.lastrowid
        for texto, monto_c in conceptos_finales:
            plain.execute(
                "INSERT INTO ingreso_banco_notas_conceptos (link_id, concepto, monto) VALUES (%s,%s,%s)",
                (new_id, texto, monto_c)
            )
        if marcar_pagada:
            plain.execute("UPDATE notas_pago SET status='pagado' WHERE id=%s", (nota_id,))
        # El dinero cayó en el banco del ingreso — reflejarlo como lugar de
        # pago de la nota si no tenía uno.
        plain.execute("SELECT banco FROM ingresos_banco WHERE id=%s", (ingreso_id,))
        row_banco = plain.fetchone()
        if row_banco and row_banco[0]:
            plain.execute(
                "UPDATE notas_pago SET lugar_pago=%s WHERE id=%s AND (lugar_pago IS NULL OR lugar_pago='')",
                (row_banco[0], nota_id)
            )
        db.commit()
    finally:
        plain.close(); cursor.close(); db.close()
    return {
        "message": "Ingreso ligado a la nota",
        "id": new_id,
        "diferencia": diferencia,
        "requiere_justificacion": requiere_justificacion,
    }


@app.post("/ingresos-banco/{ingreso_id}/asignar-factura")
def asignar_ingreso_a_factura(ingreso_id: int, data: dict = Body(...), current=Depends(get_current_user_or_service)):
    """Igual que asignar-nota pero contra una factura: saldo pendiente = total
    menos complementos PPD timbrados menos ingresos ya ligados. Si el monto
    cuadra (o los conceptos justifican la diferencia) marca facturas_pago.pagado=1."""
    factura_id = data.get('factura_id')
    monto_aplicado = data.get('monto_aplicado')
    conceptos = data.get('conceptos') or []
    if not factura_id or monto_aplicado is None or float(monto_aplicado) <= 0:
        raise HTTPException(status_code=400, detail="Se requiere 'factura_id' y 'monto_aplicado' (> 0)")
    monto_aplicado = float(monto_aplicado)

    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    plain = db.cursor()
    try:
        saldo_pendiente = _saldo_pendiente_factura(plain, factura_id)
        diferencia, requiere_justificacion, conceptos_finales, marcar_pagada = _conciliar_ingreso(
            cursor, ingreso_id, saldo_pendiente, monto_aplicado, conceptos
        )
        plain.execute(
            """INSERT INTO ingreso_banco_notas
               (ingreso_id, factura_id, monto_aplicado, diferencia, requiere_justificacion, creado_por)
               VALUES (%s,%s,%s,%s,%s,%s)""",
            (ingreso_id, factura_id, monto_aplicado, diferencia, int(requiere_justificacion), current.get("username"))
        )
        new_id = plain.lastrowid
        for texto, monto_c in conceptos_finales:
            plain.execute(
                "INSERT INTO ingreso_banco_notas_conceptos (link_id, concepto, monto) VALUES (%s,%s,%s)",
                (new_id, texto, monto_c)
            )
        if marcar_pagada:
            plain.execute("UPDATE facturas_pago SET pagado=1 WHERE id=%s", (factura_id,))
        plain.execute("SELECT banco FROM ingresos_banco WHERE id=%s", (ingreso_id,))
        row_banco = plain.fetchone()
        if row_banco and row_banco[0]:
            plain.execute(
                "UPDATE facturas_pago SET lugar_pago=%s WHERE id=%s AND (lugar_pago IS NULL OR lugar_pago='')",
                (row_banco[0], factura_id)
            )
        db.commit()
    finally:
        plain.close(); cursor.close(); db.close()
    return {
        "message": "Ingreso ligado a la factura",
        "id": new_id,
        "diferencia": diferencia,
        "requiere_justificacion": requiere_justificacion,
    }


def _desligar_link(cursor, link_id: int) -> bool:
    """Borra una liga ingreso↔(nota|factura) y reabre saldo/lugar_pago del
    documento. `cursor` plano. No hace commit. False si no existe."""
    cursor.execute(
        """SELECT ibn.nota_id, ibn.factura_id, ib.banco
           FROM ingreso_banco_notas ibn JOIN ingresos_banco ib ON ib.id = ibn.ingreso_id
           WHERE ibn.id=%s""",
        (link_id,)
    )
    link = cursor.fetchone()
    if not link:
        return False
    nota_id, factura_id, banco = link
    cursor.execute("DELETE FROM ingreso_banco_notas_conceptos WHERE link_id=%s", (link_id,))
    cursor.execute("DELETE FROM ingreso_banco_notas WHERE id=%s", (link_id,))
    if nota_id:
        if _saldo_pendiente_nota(cursor, nota_id) > TOLERANCIA_CONCILIACION_PAGOS:
            cursor.execute(
                "UPDATE notas_pago SET status='pendiente de pago' WHERE id=%s AND status='pagado'",
                (nota_id,)
            )
        # lugar_pago lo puso asignar-nota desde el banco del ingreso; si ya
        # no queda ningún ingreso de ese banco ligado, se limpia.
        cursor.execute(
            """UPDATE notas_pago SET lugar_pago=NULL
               WHERE id=%s AND lugar_pago=%s AND NOT EXISTS (
                 SELECT 1 FROM ingreso_banco_notas ibn JOIN ingresos_banco ib ON ib.id = ibn.ingreso_id
                 WHERE ibn.nota_id=%s AND ib.banco=%s)""",
            (nota_id, banco, nota_id, banco)
        )
    if factura_id:
        if _saldo_pendiente_factura(cursor, factura_id) > TOLERANCIA_CONCILIACION_PAGOS:
            cursor.execute("UPDATE facturas_pago SET pagado=0 WHERE id=%s", (factura_id,))
        cursor.execute(
            """UPDATE facturas_pago SET lugar_pago=NULL
               WHERE id=%s AND lugar_pago=%s AND NOT EXISTS (
                 SELECT 1 FROM ingreso_banco_notas ibn JOIN ingresos_banco ib ON ib.id = ibn.ingreso_id
                 WHERE ibn.factura_id=%s AND ib.banco=%s)""",
            (factura_id, banco, factura_id, banco)
        )
    return True


@app.delete("/ingreso-banco-notas/{link_id}")
def desligar_ingreso_nota(link_id: int):
    """Quita la liga — libera el monto de vuelta al ingreso y reabre el
    saldo pendiente de la nota. No borra el ingreso ni su comprobante.
    Si con eso la nota/factura vuelve a tener saldo, se regresa a no pagada."""
    db = get_db_connection()
    cursor = db.cursor()
    try:
        if not _desligar_link(cursor, link_id):
            raise HTTPException(status_code=404, detail="Liga no encontrada")
        db.commit()
    finally:
        cursor.close()
        db.close()
    return {"message": "Ingreso desligado de la nota"}


@app.get("/notas-pago/{nota_id}/ingresos-banco")
def get_ingresos_ligados_a_nota(nota_id: int, request: Request = None):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute(
        """SELECT ibn.*, ib.banco, ib.imeis, ib.fecha_transaccion, ib.comprobante_path,
                  ib.monto AS ingreso_monto, ib.usuario, ib.cuenta_origen,
                  ib.referencia_comprobante, ib.clave_rastreo
           FROM ingreso_banco_notas ibn
           JOIN ingresos_banco ib ON ib.id = ibn.ingreso_id
           WHERE ibn.nota_id=%s ORDER BY ibn.id DESC""",
        (nota_id,)
    )
    rows = cursor.fetchall()
    conceptos_por_link = _conceptos_por_link(cursor, [r['id'] for r in rows])
    for r in rows:
        r['imeis'] = json.loads(r['imeis']) if isinstance(r['imeis'], str) else (r['imeis'] or [])
        r['comprobante_url'] = build_public_url(r.get('comprobante_path'), request)
        r['monto_aplicado'] = float(r['monto_aplicado'])
        r['diferencia'] = float(r['diferencia'])
        if r.get('ingreso_monto') is not None:
            r['ingreso_monto'] = float(r['ingreso_monto'])
        r['conceptos'] = conceptos_por_link.get(r['id'], [])
        if r.get('fecha_transaccion') and hasattr(r['fecha_transaccion'], 'isoformat'):
            r['fecha_transaccion'] = r['fecha_transaccion'].isoformat()
        if r.get('creado_fecha') and hasattr(r['creado_fecha'], 'isoformat'):
            r['creado_fecha'] = r['creado_fecha'].isoformat()
    cursor.close()
    db.close()
    return rows


@app.get("/facturas-pago/{factura_id}/ingresos-banco")
def get_ingresos_ligados_a_factura(factura_id: int, request: Request = None):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute(
        """SELECT ibn.*, ib.banco, ib.imeis, ib.fecha_transaccion, ib.comprobante_path,
                  ib.monto AS ingreso_monto, ib.usuario, ib.cuenta_origen,
                  ib.referencia_comprobante, ib.clave_rastreo
           FROM ingreso_banco_notas ibn
           JOIN ingresos_banco ib ON ib.id = ibn.ingreso_id
           WHERE ibn.factura_id=%s ORDER BY ibn.id DESC""",
        (factura_id,)
    )
    rows = cursor.fetchall()
    conceptos_por_link = _conceptos_por_link(cursor, [r['id'] for r in rows])
    for r in rows:
        r['imeis'] = json.loads(r['imeis']) if isinstance(r['imeis'], str) else (r['imeis'] or [])
        r['comprobante_url'] = build_public_url(r.get('comprobante_path'), request)
        r['monto_aplicado'] = float(r['monto_aplicado'])
        r['diferencia'] = float(r['diferencia'])
        if r.get('ingreso_monto') is not None:
            r['ingreso_monto'] = float(r['ingreso_monto'])
        r['conceptos'] = conceptos_por_link.get(r['id'], [])
        if r.get('fecha_transaccion') and hasattr(r['fecha_transaccion'], 'isoformat'):
            r['fecha_transaccion'] = r['fecha_transaccion'].isoformat()
        if r.get('creado_fecha') and hasattr(r['creado_fecha'], 'isoformat'):
            r['creado_fecha'] = r['creado_fecha'].isoformat()
    cursor.close()
    db.close()
    return rows


@app.put("/retiros-banco/{retiro_id}/validado")
def validar_retiro_banco(retiro_id: int, data: dict = Body(...)):
    validado = 1 if data.get('validado') else 0
    db = get_db_connection()
    cursor = db.cursor()
    try:
        cursor.execute("ALTER TABLE retiros_banco ADD COLUMN validado TINYINT(1) NOT NULL DEFAULT 0")
        db.commit()
    except Exception:
        pass
    cursor.execute("UPDATE retiros_banco SET validado=%s WHERE id=%s", (validado, retiro_id))
    db.commit()
    affected = cursor.rowcount
    cursor.close()
    db.close()
    if affected == 0:
        raise HTTPException(status_code=404, detail="Retiro no encontrado")
    return {"message": "Validado actualizado", "id": retiro_id, "validado": bool(validado)}

class ReordenarBancosRequest(BaseModel):
    orden: List[dict]  # [{key: "nota-5", orden: int}, ...] — key = f"{tipo}-{id}" como en Bancos.vue

_TABLA_POR_PREFIJO_BANCOS = {
    'nota': 'notas_pago',
    'factura': 'facturas_pago',
    'mov': 'movimientos_dinero',
    'retiro': 'retiros_banco',
    'pagonota': 'pagos_nota',
    'ingreso': 'ingresos_banco',
}

@app.put("/bancos/reordenar")
def reordenar_bancos(data: ReordenarBancosRequest):
    """Orden manual de la tabla unificada de Comprobantes (mismo mecanismo que
    /reportes-servicio/reordenar), pero las filas vienen de 4 tablas distintas
    (notas_pago, facturas_pago, movimientos_dinero, retiros_banco) — el key
    "tipo-id" que ya arma Bancos.vue dice a qué tabla va cada UPDATE."""
    if not data.orden:
        raise HTTPException(status_code=400, detail="Se requiere 'orden'")
    grupos = {}
    for item in data.orden:
        key, orden = item.get('key'), item.get('orden')
        if key is None or orden is None:
            continue
        prefijo, _, id_str = str(key).rpartition('-')
        if prefijo not in _TABLA_POR_PREFIJO_BANCOS or not id_str.isdigit():
            continue
        grupos.setdefault(prefijo, []).append((int(id_str), orden))
    if not grupos:
        raise HTTPException(status_code=400, detail="Sin pares key/orden válidos")

    db = get_db_connection()
    cursor = db.cursor()
    total = 0
    for prefijo, pares in grupos.items():
        tabla = _TABLA_POR_PREFIJO_BANCOS[prefijo]
        try:
            cursor.execute(f"ALTER TABLE {tabla} ADD COLUMN orden_manual INT NULL")
            db.commit()
        except Exception:
            pass
        ids = [rid for rid, _ in pares]
        case_sql = " ".join("WHEN %s THEN %s" for _ in pares)
        case_params = [v for par in pares for v in par]
        placeholders = ",".join(["%s"] * len(ids))
        cursor.execute(
            f"UPDATE {tabla} SET orden_manual = CASE id {case_sql} END WHERE id IN ({placeholders})",
            (*case_params, *ids)
        )
        total += len(pares)
    db.commit()
    cursor.close()
    db.close()
    return {"message": "Orden actualizado", "total": total}

@app.put("/retiros-banco/{retiro_id}/aprobar")
def aprobar_retiro_banco(retiro_id: int, current=Depends(get_current_user)):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT id, username, perfil FROM usuarios WHERE id=%s", (current["user_id"],))
    user = cursor.fetchone()
    if not user:
        cursor.close(); db.close()
        raise HTTPException(status_code=404, detail="Usuario no encontrado")

    cursor.execute("SELECT id, estatus FROM retiros_banco WHERE id=%s", (retiro_id,))
    retiro = cursor.fetchone()
    if not retiro:
        cursor.close(); db.close()
        raise HTTPException(status_code=404, detail="Retiro no encontrado")

    cursor2 = db.cursor()
    cursor2.execute(
        "UPDATE retiros_banco SET estatus='aprobado', aprobado_por=%s, aprobado_fecha=NOW() WHERE id=%s",
        (user.get("username"), retiro_id)
    )
    db.commit()
    cursor2.close(); cursor.close(); db.close()
    return {"message": "Retiro aprobado"}

@app.put("/retiros-banco/{retiro_id}/rechazar")
def rechazar_retiro_banco(retiro_id: int, current=Depends(get_current_user)):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT id, username, perfil FROM usuarios WHERE id=%s", (current["user_id"],))
    user = cursor.fetchone()
    if not user:
        cursor.close(); db.close()
        raise HTTPException(status_code=404, detail="Usuario no encontrado")

    cursor.execute("SELECT id FROM retiros_banco WHERE id=%s", (retiro_id,))
    if not cursor.fetchone():
        cursor.close(); db.close()
        raise HTTPException(status_code=404, detail="Retiro no encontrado")

    cursor2 = db.cursor()
    cursor2.execute(
        "UPDATE retiros_banco SET estatus='rechazado', aprobado_por=%s, aprobado_fecha=NOW() WHERE id=%s",
        (user.get("username"), retiro_id)
    )
    db.commit()
    cursor2.close(); cursor.close(); db.close()
    return {"message": "Retiro rechazado"}

@app.put("/retiros-banco/{retiro_id}/pendiente")
def marcar_pendiente_retiro_banco(retiro_id: int, current=Depends(get_current_user)):
    """Regresa un retiro a 'pendiente' (tercer estado del selector de estatus)."""
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute("SELECT id FROM retiros_banco WHERE id=%s", (retiro_id,))
    if not cursor.fetchone():
        cursor.close(); db.close()
        raise HTTPException(status_code=404, detail="Retiro no encontrado")
    cursor.execute(
        "UPDATE retiros_banco SET estatus='pendiente', aprobado_por=NULL, aprobado_fecha=NULL WHERE id=%s",
        (retiro_id,)
    )
    db.commit()
    cursor.close(); db.close()
    return {"message": "Retiro marcado como pendiente"}

@app.put("/retiros-banco/{retiro_id}")
def editar_retiro_banco(retiro_id: int, data: dict = Body(...), current=Depends(get_current_user)):
    """Edita monto/motivo de un retiro. Solo mientras está 'pendiente' — una
    vez aprobado queda como registro fijo (mismo criterio que /eliminar)."""
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT id, estatus FROM retiros_banco WHERE id=%s", (retiro_id,))
    retiro = cursor.fetchone()
    if not retiro:
        cursor.close(); db.close()
        raise HTTPException(status_code=404, detail="Retiro no encontrado")
    if retiro.get("estatus") != "pendiente":
        cursor.close(); db.close()
        raise HTTPException(status_code=400, detail="Solo se puede editar un retiro pendiente")

    campos = []
    valores = []
    if "monto" in data:
        monto = float(data["monto"] or 0)
        if monto <= 0:
            cursor.close(); db.close()
            raise HTTPException(status_code=400, detail="El monto debe ser mayor a 0")
        campos.append("monto=%s"); valores.append(monto)
    if "motivo" in data:
        campos.append("motivo=%s"); valores.append(data["motivo"] or None)
    if "usuario" in data:
        campos.append("usuario=%s"); valores.append(data["usuario"] or None)
    if "fecha" in data:
        campos.append("creado_fecha=%s"); valores.append(data["fecha"] or None)
    if "orden_manual" in data:
        campos.append("orden_manual=%s"); valores.append(data["orden_manual"])
    if not campos:
        cursor.close(); db.close()
        raise HTTPException(status_code=400, detail="Nada que actualizar")

    valores.append(retiro_id)
    cursor2 = db.cursor()
    cursor2.execute(f"UPDATE retiros_banco SET {', '.join(campos)} WHERE id=%s", valores)
    db.commit()
    cursor2.close(); cursor.close(); db.close()
    return {"message": "Retiro actualizado", "id": retiro_id}

@app.delete("/retiros-banco/{retiro_id}")
def eliminar_retiro_banco(retiro_id: int):
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT id, estatus, comprobante_path FROM retiros_banco WHERE id=%s", (retiro_id,))
    retiro = cursor.fetchone()
    if not retiro:
        cursor.close(); db.close()
        raise HTTPException(status_code=404, detail="Retiro no encontrado")

    cursor2 = db.cursor()
    cursor2.execute("DELETE FROM retiros_banco WHERE id=%s", (retiro_id,))
    db.commit()
    cursor2.close(); cursor.close(); db.close()

    path = retiro.get("comprobante_path")
    if path and os.path.exists(path):
        os.remove(path)
    return {"message": "Retiro eliminado"}


@app.get("/bancos/saldo-inicial")
def get_saldos_iniciales():
    db = get_db_connection()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT banco, saldo_inicial, actualizado_por, actualizado_fecha FROM bancos_saldo_inicial")
    rows = cursor.fetchall()
    cursor.close()
    db.close()
    for r in rows:
        r["saldo_inicial"] = float(r["saldo_inicial"])
        if r.get("actualizado_fecha") and hasattr(r["actualizado_fecha"], "isoformat"):
            r["actualizado_fecha"] = r["actualizado_fecha"].isoformat()
    return rows

@app.put("/bancos/saldo-inicial/{banco}")
def set_saldo_inicial(banco: str, data: dict = Body(...), current=Depends(require_admin)):
    """Saldo con el que arranca este banco al pasar a producción — se suma
    a los movimientos ya registrados para calcular el saldo mostrado.
    Requiere Admin, igual que aprobar/rechazar retiros."""
    saldo_inicial = float(data.get("saldo_inicial") or 0)
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute(
        """INSERT INTO bancos_saldo_inicial (banco, saldo_inicial, actualizado_por, actualizado_fecha)
           VALUES (%s, %s, %s, NOW())
           ON DUPLICATE KEY UPDATE saldo_inicial=VALUES(saldo_inicial), actualizado_por=VALUES(actualizado_por), actualizado_fecha=NOW()""",
        (banco, saldo_inicial, current.get("username"))
    )
    db.commit()
    cursor.close()
    db.close()
    return {"message": "Saldo inicial actualizado", "banco": banco, "saldo_inicial": saldo_inicial}


@app.get("/bancos/observaciones")
def get_bancos_observaciones():
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute("SELECT clave, observaciones FROM bancos_observaciones")
    rows = cursor.fetchall()
    cursor.close()
    db.close()
    return {clave: obs for clave, obs in rows}

@app.put("/bancos/observaciones")
def set_bancos_observaciones(data: dict = Body(...), current=Depends(get_current_user)):
    """Vacío borra la observación."""
    clave = (data.get("clave") or "").strip()
    observaciones = (data.get("observaciones") or "").strip()
    if not clave:
        raise HTTPException(status_code=400, detail="Se requiere 'clave'")
    db = get_db_connection()
    cursor = db.cursor()
    if observaciones:
        cursor.execute(
            """INSERT INTO bancos_observaciones (clave, observaciones, actualizado_por, actualizado_fecha)
               VALUES (%s, %s, %s, NOW())
               ON DUPLICATE KEY UPDATE observaciones=VALUES(observaciones), actualizado_por=VALUES(actualizado_por), actualizado_fecha=NOW()""",
            (clave, observaciones, current.get("username"))
        )
    else:
        cursor.execute("DELETE FROM bancos_observaciones WHERE clave=%s", (clave,))
    db.commit()
    cursor.close()
    db.close()
    return {"clave": clave, "observaciones": observaciones}


# ═══════════════════════════════════════════════════════════════════════
# ══════════════ PLATAFORMAS IOP / TRACKSOLID ═════════════════════════
# ═══════════════════════════════════════════════════════════════════════

import hashlib
import time as _time
import requests as _requests
import threading as _threading

# ---------- IOP GPS Client ----------
# Nota: esta clase se usaba antes instanciándose de nuevo (`IOPGPSClient()`) en
# cada request de los endpoints /api/plataformas/* — eso descartaba el token
# cacheado al terminar cada request y forzaba un POST /api/auth nuevo en CADA
# consulta (a diferencia de Tracksolid, que sí reutiliza un cliente singleton).
# Bajo ráfagas de requests eso dispara auths concurrentes/repetidos contra IOP
# y produce fallos intermitentes. Ver _get_iop_client() más abajo: ahora se
# reutiliza una sola instancia (mismo patrón que _get_tracksolid_client), con
# lock para evitar reautenticaciones concurrentes y un reintento automático si
# el token cacheado resulta inválido (p. ej. revocado del lado de IOP).
class IOPGPSClient:
    TOKEN_MARGIN_SECONDS = 300

    def __init__(self):
        self.appid = os.getenv("IOPGPS_APPID", "")
        self.secret_key = os.getenv("IOPGPS_SECRET_KEY", "")
        self.base_url = os.getenv("IOPGPS_BASE_URL", "https://open.iopgps.com")
        self._access_token = None
        self._token_expires_at = 0
        self._auth_lock = _threading.Lock()

    def _md5(self, text: str) -> str:
        return hashlib.md5(text.encode()).hexdigest().lower()

    def _is_token_valid(self) -> bool:
        return (
            self._access_token is not None
            and _time.time() < (self._token_expires_at - self.TOKEN_MARGIN_SECONDS)
        )

    def authenticate(self, force: bool = False):
        with self._auth_lock:
            # Otro hilo ya pudo haber refrescado el token mientras esperábamos el lock.
            if not force and self._is_token_valid():
                print(f"[IOP] authenticate() llamado pero token sigue vigente, se omite (force={force})")
                return
            t0 = _time.time()
            timestamp = int(t0)
            signature = self._md5(self._md5(self.secret_key) + str(timestamp))
            print(f"[IOP] POST {self.base_url}/api/auth  force={force}  appid={self.appid[:6]}...")
            try:
                resp = _requests.post(
                    f"{self.base_url}/api/auth",
                    json={"appid": self.appid, "time": timestamp, "signature": signature},
                    headers={"Content-Type": "application/json"},
                    timeout=15,
                )
                data = resp.json()
            except Exception as e:
                print(f"[IOP] auth FALLÓ en {_time.time()-t0:.2f}s: {e}")
                raise Exception(f"IOP auth error: no se pudo contactar {self.base_url}/api/auth ({e})")
            if data.get("code") != 0:
                print(f"[IOP] auth rechazado en {_time.time()-t0:.2f}s: code={data.get('code')} result={data.get('result')}")
                raise Exception(f"IOP auth error: {data.get('result')}")
            self._access_token = data["accessToken"]
            self._token_expires_at = _time.time() + data.get("expiresIn", 7200000) / 1000
            print(f"[IOP] auth OK en {_time.time()-t0:.2f}s, expira en {data.get('expiresIn', 7200000)/1000:.0f}s")

    def _get_token(self) -> str:
        if not self._is_token_valid():
            self.authenticate()
        return self._access_token

    def _headers(self):
        return {"accessToken": self._get_token(), "Content-Type": "application/json"}

    # Ejecuta una llamada IOP. code != 0 en estos endpoints casi siempre es un
    # resultado de negocio normal ("dispositivo no encontrado", etc.), NO un
    # token inválido — reautenticar en cada code!=0 dispara un /api/auth extra
    # por cada intento sin resultado (device/detail, device/detail/page,
    # vehicle/status, device/info se prueban en cascada en search_devices) y,
    # si IOP tarda o rechaza ese auth de más, revienta una búsqueda que en
    # realidad solo necesitaba decir "no encontrado". Por eso el reintento
    # solo se dispara si el propio mensaje de error de IOP menciona el token.
    def _call(self, request_fn):
        had_cached_token = self._is_token_valid()
        t0 = _time.time()
        try:
            resp = request_fn()
        except Exception as e:
            print(f"[IOP] _call FALLÓ en {_time.time()-t0:.2f}s: {e}")
            raise Exception(f"IOP request error: {e}")
        print(f"[IOP] _call resp en {_time.time()-t0:.2f}s: code={resp.get('code') if isinstance(resp, dict) else '?'}")
        if had_cached_token and isinstance(resp, dict) and resp.get("code") not in (0, None):
            mensaje = str(resp.get("result") or resp.get("message") or "").lower()
            if "token" in mensaje:
                print(f"[IOP] code={resp.get('code')} menciona 'token' -> reauth forzado y reintento")
                self.authenticate(force=True)
                resp = request_fn()
            else:
                print(f"[IOP] code={resp.get('code')} sin mención de token -> NO se reautentica (resultado de negocio normal)")
        return resp

    # --- Endpoints directos (eficientes) ---

    def get_device_detail(self, imei_val: str):
        """GET /api/device/detail?imei=XXX - Consulta directa por IMEI."""
        def _do():
            resp = _requests.get(
                f"{self.base_url}/api/device/detail",
                params={"imei": imei_val},
                headers=self._headers(), timeout=15,
            )
            return resp.json()
        return self._call(_do)

    def get_device_detail_page(self, imeis: list = None, license_numbers: list = None, vins: list = None, account_id: str = None):
        """POST /api/device/detail/page - Búsqueda batch por IMEI, placa, VIN o cuenta."""
        body = {"pageSize": "100", "currentPage": "1"}
        if account_id:
            body["accountId"] = account_id
        elif imeis:
            body["imei"] = imeis
        elif license_numbers:
            body["licenseNumber"] = license_numbers
        elif vins:
            body["vin"] = vins
        def _do():
            resp = _requests.post(
                f"{self.base_url}/api/device/detail/page",
                json=body,
                headers=self._headers(), timeout=15,
            )
            return resp.json()
        return self._call(_do)

    def get_vehicle_status(self, content: str):
        """GET /api/vehicle/status?content=XXX - Busca dispositivo por contenido (IMEI, placa, etc.)."""
        def _do():
            resp = _requests.get(
                f"{self.base_url}/api/vehicle/status",
                params={"content": content},
                headers=self._headers(), timeout=15,
            )
            return resp.json()
        return self._call(_do)

    def get_device_info(self, imei_val: str = None, account: str = None):
        """GET /api/device/info - Detalle del dispositivo por IMEI o cuenta."""
        params = {}
        if imei_val:
            params["imei"] = imei_val
        if account:
            params["account"] = account
        def _do():
            resp = _requests.get(
                f"{self.base_url}/api/device/info",
                params=params,
                headers=self._headers(), timeout=15,
            )
            return resp.json()
        return self._call(_do)

    def search_devices(self, query: str):
        """
        Búsqueda inteligente: intenta primero endpoints directos.
        1. Si parece IMEI (solo dígitos, >=10 chars) → device/detail/page por IMEI
        2. Si no → vehicle/status por contenido (busca IMEI, placa, nombre)
        3. Fallback → device/info por cuenta
        Retorna siempre una lista de resultados raw.
        """
        results = []
        print(f"[IOP] search_devices('{query}') iniciando")

        # Estrategia 1: Si parece IMEI, buscar directo
        q_stripped = query.strip()
        if q_stripped.isdigit() and len(q_stripped) >= 6:
            print(f"[IOP] estrategia 1: get_device_detail('{q_stripped}')")
            detail = self.get_device_detail(q_stripped)
            if detail.get("code") == 0 and detail.get("data"):
                data = detail["data"]
                if isinstance(data, dict):
                    results = [data]
                elif isinstance(data, list):
                    results = data
                if results:
                    print(f"[IOP] estrategia 1 encontró {len(results)} resultado(s)")
                    return results

            # Intentar batch search
            print(f"[IOP] estrategia 1b: get_device_detail_page(['{q_stripped}'])")
            page_resp = self.get_device_detail_page(imeis=[q_stripped])
            if page_resp.get("code") == 0:
                data = page_resp.get("data", {})
                items = data.get("list", data.get("data", []))  # estructura puede variar
                if isinstance(items, list) and items:
                    print(f"[IOP] estrategia 1b encontró {len(items)} resultado(s)")
                    return items

        # Estrategia 2: Buscar por vehicle/status (acepta contenido libre)
        print(f"[IOP] estrategia 2: get_vehicle_status('{query}')")
        vs_resp = self.get_vehicle_status(query)
        if vs_resp.get("code") == 0 and vs_resp.get("data"):
            data = vs_resp["data"]
            if isinstance(data, list) and data:
                print(f"[IOP] estrategia 2 encontró {len(data)} resultado(s)")
                return data

        # Estrategia 3: Buscar por device/info como cuenta
        print(f"[IOP] estrategia 3: get_device_info(account='{query}')")
        info_resp = self.get_device_info(account=query)
        if info_resp.get("code") == 0 and info_resp.get("data"):
            data = info_resp["data"]
            if isinstance(data, list) and data:
                print(f"[IOP] estrategia 3 encontró {len(data)} resultado(s)")
                return data
            elif isinstance(data, dict):
                print(f"[IOP] estrategia 3 encontró 1 resultado")
                return [data]

        print(f"[IOP] search_devices('{query}') sin resultados en ninguna estrategia")
        return results


# ---------- TrackSolid Client ----------
# Usando EXACTAMENTE la misma lógica de generate_sign y get_current_date
# que ya funciona en el script original del usuario.
import pytz as _pytz

def _tracksolid_current_date():
    """Exacto de utils.py original."""
    formatter = "%Y-%m-%d %H:%M:%S"
    utc_now = datetime.now(_pytz.utc)
    return utc_now.strftime(formatter)

def _tracksolid_generate_sign(params, app_secret):
    """Exacto de utils.py original."""
    sorted_params = ''.join(f"{k}{v}" for k, v in sorted(params.items()))
    sign_str = f"{app_secret}{sorted_params}{app_secret}"
    return hashlib.md5(sign_str.encode('utf-8')).hexdigest().upper()


class TrackSolidClient:
    def __init__(self):
        self.openapi_url = os.getenv("TRACKSOLID_OPENAPI_URL", "").strip()
        self.app_key = os.getenv("TRACKSOLID_APP_KEY", "").strip()
        self.app_secret = os.getenv("TRACKSOLID_APP_SECRET", "").strip()
        self.account = os.getenv("TRACKSOLID_ACCOUNT", "").strip()
        self.password_md5 = os.getenv("TRACKSOLID_PASSWORD_MD5", "").strip()
        self._access_token = None
        self._refresh_token = None
        self._token_expires_in = 60
        self._token_time = None
        self._token_lock = _threading.Lock()
        self._last_api_call = 0.0
        self._min_api_interval = 1.5  # mínimo 1.5s entre llamadas a JIMI
        self._child_list_cache = None
        self._child_list_cache_time = None
        self._child_list_cache_ttl = 300  # 5 min cache para child_list
        self._device_list_cache = {}     # {account: {"resp": ..., "time": ...}}
        self._device_list_cache_ttl = 180  # 3 min cache para device_list por cuenta
        self._search_cache = {}           # {query: {"result": [...], "time": ...}}
        self._search_cache_ttl = 120      # 2 min cache para resultados de búsqueda

    def _send_post(self, params):
        try:
            resp = _requests.post(
                self.openapi_url,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data=params,
                timeout=15,
            )
            return resp.json()
        except _requests.exceptions.Timeout:
            raise Exception(f"Timeout conectando a Tracksolid API: {self.openapi_url}")
        except _requests.exceptions.ConnectionError as ce:
            raise Exception(f"No se pudo conectar a Tracksolid API ({self.openapi_url}): {ce}")
        except Exception as e:
            raise Exception(f"Error en llamada a Tracksolid API: {type(e).__name__}: {e}")

    def _has_token(self):
        """Retorna True si tenemos un access_token (sin importar si creemos que expiró)."""
        return self._access_token is not None

    def _is_token_expired(self):
        if not self._token_time:
            return True
        return (_time.time() - self._token_time) >= (self._token_expires_in - 10)

    def _ensure_valid_token(self):
        with self._token_lock:
            if not self._has_token() or self._is_token_expired():
                self._get_access_token()

    def _get_access_token(self):
        self._throttle()
        param_map = {
            "app_key": self.app_key,
            "v": "1.0",
            "timestamp": _tracksolid_current_date(),
            "sign_method": "md5",
            "format": "json",
            "method": "jimi.oauth.token.get",
            "user_id": self.account,
            "user_pwd_md5": self.password_md5,
            "expires_in": "7200",
        }
        sign = _tracksolid_generate_sign(param_map, self.app_secret)
        param_map["sign"] = sign
        resp = self._send_post(param_map)
        if resp.get("code") == 0:
            self._update_token(resp["result"])
        else:
            raise Exception(f"TrackSolid auth error: {resp.get('message')} (code: {resp.get('code')})")

    def _refresh_access_token(self):
        self._throttle()
        param_map = {
            "app_key": self.app_key,
            "v": "1.0",
            "timestamp": _tracksolid_current_date(),
            "sign_method": "md5",
            "format": "json",
            "method": "jimi.oauth.token.refresh",
            "access_token": self._access_token,
            "refresh_token": self._refresh_token,
            "expires_in": "7200",
        }
        sign = _tracksolid_generate_sign(param_map, self.app_secret)
        param_map["sign"] = sign
        resp = self._send_post(param_map)
        if resp.get("code") == 0:
            self._update_token(resp["result"])
        else:
            # Refresh falló: limpiar y hacer auth completa
            self._refresh_token = None
            self._get_access_token()

    def _update_token(self, result):
        self._access_token = result["accessToken"]
        self._refresh_token = result.get("refreshToken", self._refresh_token)
        expires_raw = result.get("expiresIn", 7200)
        expires_val = int(expires_raw)
        # Si viene en milisegundos (>100000), convertir a segundos
        if expires_val > 100000:
            expires_val = expires_val // 1000
        self._token_expires_in = expires_val
        self._token_time = _time.time()

    def _force_full_reauth(self):
        """Limpia tokens y fuerza autenticación completa desde cero."""
        with self._token_lock:
            self._access_token = None
            self._refresh_token = None
            self._token_time = None
            self._get_access_token()

    def _throttle(self):
        """Espera lo necesario para respetar el intervalo mínimo entre llamadas."""
        now = _time.time()
        elapsed = now - self._last_api_call
        if elapsed < self._min_api_interval:
            _time.sleep(self._min_api_interval - elapsed)
        self._last_api_call = _time.time()

    def _api_call(self, build_params_fn):
        self._ensure_valid_token()
        self._throttle()
        resp = build_params_fn()
        code = resp.get("code")
        # Token inválido/expirado: refrescar y reintentar UNA vez
        if code == 1004:
            with self._token_lock:
                if self._refresh_token:
                    try:
                        self._refresh_access_token()
                    except Exception:
                        self._access_token = None
                        self._refresh_token = None
                        self._token_time = None
                        self._get_access_token()
                else:
                    self._access_token = None
                    self._token_time = None
                    self._get_access_token()
            self._throttle()
            resp = build_params_fn()
        # Rate limit: esperar con backoff, reintentar SIN re-autenticar
        elif code == 1006:
            for attempt in range(3):
                wait = 3 * (attempt + 1)  # 3s, 6s, 9s
                _time.sleep(wait)
                self._throttle()
                resp = build_params_fn()
                if resp.get("code") != 1006:
                    break
        return resp

    def fetch_child_list(self, use_cache=True):
        # Retornar caché si está vigente
        if use_cache and self._child_list_cache is not None and self._child_list_cache_time:
            age = _time.time() - self._child_list_cache_time
            if age < self._child_list_cache_ttl:
                return self._child_list_cache

        def _do():
            params = {
                "app_key": self.app_key, "v": "1.0",
                "timestamp": _tracksolid_current_date(), "sign_method": "md5",
                "format": "json", "method": "jimi.user.child.list",
                "access_token": self._access_token, "target": self.account,
            }
            params["sign"] = _tracksolid_generate_sign(params, self.app_secret)
            return self._send_post(params)
        resp = self._api_call(_do)
        if resp.get("code") == 0:
            self._child_list_cache = resp
            self._child_list_cache_time = _time.time()
        return resp

    def fetch_device_list(self, target_account):
        # Cache por cuenta
        cached = self._device_list_cache.get(target_account)
        if cached and (_time.time() - cached["time"]) < self._device_list_cache_ttl:
            return cached["resp"]

        def _do():
            params = {
                "app_key": self.app_key, "v": "1.0",
                "timestamp": _tracksolid_current_date(), "sign_method": "md5",
                "format": "json", "method": "jimi.user.device.list",
                "access_token": self._access_token, "target": target_account,
            }
            params["sign"] = _tracksolid_generate_sign(params, self.app_secret)
            return self._send_post(params)
        resp = self._api_call(_do)
        if resp.get("code") == 0:
            self._device_list_cache[target_account] = {"resp": resp, "time": _time.time()}
        return resp

    def fetch_device_detail(self, imei_val):
        def _do():
            params = {
                "app_key": self.app_key, "v": "1.0",
                "timestamp": _tracksolid_current_date(), "sign_method": "md5",
                "format": "json", "method": "jimi.track.device.detail",
                "access_token": self._access_token, "imei": imei_val,
            }
            params["sign"] = _tracksolid_generate_sign(params, self.app_secret)
            return self._send_post(params)
        return self._api_call(_do)

    def list_instructions(self, imei_val):
        """jimi.open.instruction.list — comandos soportados por el dispositivo."""
        def _do():
            params = {
                "app_key": self.app_key, "v": "1.0",
                "timestamp": _tracksolid_current_date(), "sign_method": "md5",
                "format": "json", "method": "jimi.open.instruction.list",
                "access_token": self._access_token, "imei": imei_val,
            }
            params["sign"] = _tracksolid_generate_sign(params, self.app_secret)
            return self._send_post(params)
        return self._api_call(_do)

    def send_instruction(self, imei_val, order_id, inst_template, params_list, is_cover=True):
        """jimi.open.instruction.send — manda uno de los comandos que trae
        list_instructions() al dispositivo. inst_param_json va serializado
        como JSON string con {inst_id, inst_template, params, is_cover},
        donde inst_template es el orderContent tal cual lo dio
        list_instructions() (ej. "{0}") y params sustituye sus placeholders
        en orden."""
        def _do():
            inst_param_json = json.dumps({
                "inst_id": str(order_id),
                "inst_template": inst_template,
                "params": params_list,
                "is_cover": is_cover,
            })
            params = {
                "app_key": self.app_key, "v": "1.0",
                "timestamp": _tracksolid_current_date(), "sign_method": "md5",
                "format": "json", "method": "jimi.open.instruction.send",
                "access_token": self._access_token, "imei": imei_val, "orderId": order_id,
                "inst_param_json": inst_param_json,
            }
            params["sign"] = _tracksolid_generate_sign(params, self.app_secret)
            return self._send_post(params)
        return self._api_call(_do)

    # --- Caché de dispositivos ---
    _device_cache = {}     # {imei: {device_info + _account + _accountName}}
    _cache_building = False
    _cache_built_at = None

    def build_device_cache(self):
        """Itera TODAS las sub-cuentas y construye un índice IMEI → device."""
        if self._cache_building:
            return {"status": "already_building"}
        TrackSolidClient._cache_building = True
        try:
            self._ensure_valid_token()
            child_resp = self.fetch_child_list()
            if child_resp.get("code") != 0:
                return {"status": "error", "message": f"child_list failed: {child_resp.get('message')}"}
            sub_accounts = child_resp.get("result", [])
            cache = {}
            errores = 0
            for i, sub in enumerate(sub_accounts):
                acc = sub.get("account", "")
                name = sub.get("name", acc)
                try:
                    dev_resp = self.fetch_device_list(acc)
                    if dev_resp.get("code") != 0:
                        errores += 1
                        continue
                    devices = dev_resp.get("result", [])
                    if not isinstance(devices, list):
                        continue
                    for dev in devices:
                        imei = str(dev.get("imei", ""))
                        if imei:
                            dev["_account"] = acc
                            dev["_accountName"] = name
                            cache[imei] = dev
                except Exception:
                    errores += 1
                # Rate limit: pausa cada 3 cuentas
                if i % 3 == 2:
                    _time.sleep(1.0)
            TrackSolidClient._device_cache = cache
            TrackSolidClient._cache_built_at = _time.time()
            return {"status": "ok", "total_devices": len(cache), "total_accounts": len(sub_accounts), "errores": errores}
        finally:
            TrackSolidClient._cache_building = False

    def search_devices(self, query: str):
        """
        Búsqueda en Tracksolid:
        0. Si el query es un IMEI puro → jimi.track.device.detail directo
           (no necesita cuenta ni escanear sub-cuentas — instantáneo, ver
           https://tracksolidprodocs.jimicloud.com/overview/getting-started.html).
        1. Cache de búsquedas recientes (instantáneo)
        2. Si hay caché de dispositivos, buscar ahí (instantáneo)
        3. Sin caché: buscar por cuenta en child_list, luego listar dispositivos
        """
        q_stripped = query.strip()
        q = query.lower().strip()

        # 0. Si parece IMEI, intentar consulta directa primero (mismo patrón
        # que IOPGPSClient.search_devices con get_device_detail) — evita
        # depender del caché de 3000 sub-cuentas para el caso común.
        if q_stripped.isdigit() and len(q_stripped) >= 6:
            detail = {}
            for intento in range(2):
                try:
                    detail = self.fetch_device_detail(q_stripped)
                    if detail.get("code") == 0:
                        break
                except Exception:
                    detail = {}
                _time.sleep(1.5)
            if detail.get("code") == 0 and detail.get("result"):
                raw = detail["result"]
                dev = raw[0] if isinstance(raw, list) and raw else raw
                if isinstance(dev, dict):
                    dev.setdefault("_account", dev.get("account", ""))
                    dev.setdefault("_accountName", dev.get("customerName", ""))
                    self._search_cache[q] = {"result": [dev], "time": _time.time()}
                    return [dev]

        # 1. Cache de búsquedas recientes
        cached_search = self._search_cache.get(q)
        if cached_search and (_time.time() - cached_search["time"]) < self._search_cache_ttl:
            return cached_search["result"]

        results = []

        # 1. Si hay caché global de dispositivos, buscar ahí
        if self._device_cache:
            # Match exacto por IMEI
            if q_stripped in self._device_cache:
                return [self._device_cache[q_stripped]]
            # Match parcial
            for imei, dev in self._device_cache.items():
                dev_name = str(dev.get("deviceName", "")).lower()
                acc = str(dev.get("_account", "")).lower()
                acc_name = str(dev.get("_accountName", "")).lower()
                if q in imei or q in dev_name or q in acc or q in acc_name:
                    results.append(dev)
                    if len(results) >= 20:
                        break
            self._search_cache[q] = {"result": results, "time": _time.time()}
            return results

        # 2. Sin caché: buscar por cuenta en child_list
        child_resp = self.fetch_child_list()
        if child_resp.get("code") != 0:
            return results
        sub_accounts = child_resp.get("result", [])

        # Filtrar sub-cuentas cuyo nombre/account coincida con la búsqueda
        matched = [
            sub for sub in sub_accounts
            if q in sub.get("account", "").lower() or q in sub.get("name", "").lower()
        ]
        # Si no matcheó por nombre pero es dígito, probar las primeras 10
        if not matched and q_stripped.isdigit():
            matched = sub_accounts[:10]

        for i, sub in enumerate(matched[:5]):
            acc_name = sub.get("account", "")
            acc_display = sub.get("name", acc_name)
            dev_resp = self.fetch_device_list(acc_name)
            if dev_resp.get("code") == 1006:
                break  # Rate limited, dejar de iterar
            if dev_resp.get("code") != 0:
                continue
            devices = dev_resp.get("result", [])
            if not isinstance(devices, list):
                continue
            for dev in devices:
                dev_imei = str(dev.get("imei", ""))
                dev_name = str(dev.get("deviceName", "")).lower()
                if q in dev_imei or q in dev_name or q in acc_name.lower() or q in acc_display.lower():
                    dev["_account"] = acc_name
                    dev["_accountName"] = acc_display
                    results.append(dev)
        self._search_cache[q] = {"result": results, "time": _time.time()}
        return results


# ---------- Singleton de TrackSolid para reusar token ----------
_tracksolid_client = None
def _get_tracksolid_client():
    global _tracksolid_client
    if _tracksolid_client is None:
        _tracksolid_client = TrackSolidClient()
    return _tracksolid_client


# ---------- Singleton de IOP para reusar token (ver nota en IOPGPSClient) ----------
_iop_client = None
def _get_iop_client():
    global _iop_client
    if _iop_client is None:
        _iop_client = IOPGPSClient()
    return _iop_client

# ---------- Endpoints de búsqueda en plataformas ----------

@app.get("/api/plataformas/buscar")
def buscar_en_plataforma(q: str = Query(..., min_length=2), plataforma: str = Query(...)):
    """
    Busca dispositivos en IOP o Tracksolid.
    Retorna el response RAW de la API en un array para que el frontend
    pueda mostrarlos en un dropdown y el usuario seleccione.
    """
    plat = plataforma.lower().strip()
    try:
        if plat == "iop":
            if not os.getenv("IOPGPS_APPID"):
                raise HTTPException(status_code=400, detail="Credenciales IOP no configuradas en .env")
            client = _get_iop_client()
            devices = client.search_devices(q)
            return {"plataforma": "iop", "total": len(devices), "resultados": devices}
        elif plat in ("tracksolid", "track"):
            if not os.getenv("TRACKSOLID_APP_KEY"):
                raise HTTPException(status_code=400, detail="Credenciales Tracksolid no configuradas en .env")
            client = _get_tracksolid_client()
            devices = client.search_devices(q)
            cache_info = {
                "cache_size": len(client._device_cache),
                "cache_built": client._cache_built_at is not None,
                "cache_building": client._cache_building,
            }
            return {"plataforma": "tracksolid", "total": len(devices), "resultados": devices, "_cache": cache_info}
        else:
            raise HTTPException(status_code=400, detail=f"Plataforma no soportada: {plataforma}")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/plataformas/debug")
def debug_plataformas():
    """Endpoint temporal para diagnosticar credenciales."""
    import traceback as _tb
    ts_key = os.getenv("TRACKSOLID_APP_KEY", "").strip()
    ts_account = os.getenv("TRACKSOLID_ACCOUNT", "").strip()
    ts_url = os.getenv("TRACKSOLID_OPENAPI_URL", "").strip()
    ts_secret = os.getenv("TRACKSOLID_APP_SECRET", "").strip()
    ts_pwd = os.getenv("TRACKSOLID_PASSWORD_MD5", "").strip()
    iop_appid = os.getenv("IOPGPS_APPID", "").strip()
    iop_base = os.getenv("IOPGPS_BASE_URL", "").strip()

    result = {
        "env": {
            "tracksolid": {
                "url": ts_url,
                "app_key_len": len(ts_key),
                "app_key_first4": ts_key[:4] if ts_key else "(vacío)",
                "app_secret_len": len(ts_secret),
                "account": ts_account,
                "account_repr": repr(ts_account),
                "password_md5_len": len(ts_pwd),
                "password_md5_first6": ts_pwd[:6] if ts_pwd else "(vacío)",
            },
            "iop": {
                "appid": iop_appid,
                "base_url": iop_base,
            }
        },
    }

    # Intentar auth de Tracksolid con logging detallado
    if ts_key and ts_secret and ts_account and ts_pwd:
        try:
            ts = _tracksolid_current_date()
            param_map = {
                "app_key": ts_key,
                "v": "1.0",
                "timestamp": ts,
                "sign_method": "md5",
                "format": "json",
                "method": "jimi.oauth.token.get",
                "user_id": ts_account,
                "user_pwd_md5": ts_pwd,
                "expires_in": "7200",
            }
            sign = _tracksolid_generate_sign(param_map, ts_secret)
            param_map["sign"] = sign
            result["tracksolid_auth_request"] = {
                "url": ts_url,
                "timestamp_used": ts,
                "sign_generated": sign,
                "params_keys": list(param_map.keys()),
            }
            resp = _requests.post(
                ts_url,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data=param_map,
                timeout=15,
            )
            result["tracksolid_auth_response"] = resp.json()
        except Exception as e:
            result["tracksolid_auth_error"] = f"{type(e).__name__}: {e}\n{_tb.format_exc()}"

    return result


@app.post("/api/plataformas/tracksolid/rebuild-cache")
def rebuild_tracksolid_cache():
    """Construye el caché de dispositivos de TODAS las sub-cuentas de Tracksolid.
    Tarda varios minutos la primera vez (~3000 sub-cuentas)."""
    if not os.getenv("TRACKSOLID_APP_KEY"):
        raise HTTPException(status_code=400, detail="Credenciales Tracksolid no configuradas")
    client = _get_tracksolid_client()
    if client._cache_building:
        return {"status": "already_building", "cache_size": len(client._device_cache)}
    result = client.build_device_cache()
    return result


@app.get("/api/plataformas/tracksolid/cache-status")
def tracksolid_cache_status():
    """Muestra el estado del caché de Tracksolid."""
    client = _get_tracksolid_client()
    age = None
    if client._cache_built_at:
        age = int(_time.time() - client._cache_built_at)
    return {
        "cache_size": len(client._device_cache),
        "cache_building": client._cache_building,
        "cache_age_seconds": age,
    }


@app.get("/api/plataformas/dispositivo/{imei_val}")
def detalle_dispositivo_plataforma(imei_val: str, plataforma: str = Query(...)):
    """Obtiene el detalle completo de un dispositivo por IMEI (consulta directa)."""
    plat = plataforma.lower().strip()
    try:
        if plat == "iop":
            if not os.getenv("IOPGPS_APPID"):
                raise HTTPException(status_code=400, detail="Credenciales IOP no configuradas en .env")
            client = _get_iop_client()
            # Consulta directa por IMEI
            detail = client.get_device_detail(imei_val)
            if detail.get("code") == 0 and detail.get("data"):
                return {"plataforma": "iop", "dispositivo": detail["data"]}
            # Fallback: device/info
            info = client.get_device_info(imei_val=imei_val)
            if info.get("code") == 0 and info.get("data"):
                data = info["data"]
                return {"plataforma": "iop", "dispositivo": data[0] if isinstance(data, list) else data}
            raise HTTPException(status_code=404, detail="Dispositivo no encontrado en IOP")
        elif plat in ("tracksolid", "track"):
            if not os.getenv("TRACKSOLID_APP_KEY"):
                raise HTTPException(status_code=400, detail="Credenciales Tracksolid no configuradas en .env")
            client = _get_tracksolid_client()
            detail = client.fetch_device_detail(imei_val)
            if detail.get("code") == 0 and detail.get("result"):
                return {"plataforma": "tracksolid", "dispositivo": detail["result"]}
            raise HTTPException(status_code=404, detail="Dispositivo no encontrado en Tracksolid")
        else:
            raise HTTPException(status_code=400, detail=f"Plataforma no soportada: {plataforma}")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/plataformas/tracksolid/comandos/{imei_val}")
def listar_comandos_tracksolid(imei_val: str):
    """jimi.open.instruction.list — comandos que soporta ESE dispositivo
    puntual (varía por modelo, no todos soportan lo mismo)."""
    if not os.getenv("TRACKSOLID_APP_KEY"):
        raise HTTPException(status_code=400, detail="Credenciales Tracksolid no configuradas en .env")
    client = _get_tracksolid_client()
    return client.list_instructions(imei_val)


@app.post("/api/plataformas/tracksolid/comandos/{imei_val}/enviar")
def enviar_comando_tracksolid(imei_val: str, data: dict = Body(...)):
    """jimi.open.instruction.send — disparo manual. body:
    {"order_id": <id de la lista>, "inst_template": <orderContent tal cual
    list_instructions(), ej "{0}">, "params": [<valores para los
    placeholders en orden>], "is_cover": true}."""
    if not os.getenv("TRACKSOLID_APP_KEY"):
        raise HTTPException(status_code=400, detail="Credenciales Tracksolid no configuradas en .env")
    order_id = data.get("order_id")
    inst_template = data.get("inst_template")
    params_list = data.get("params")
    if not order_id or not inst_template or params_list is None:
        raise HTTPException(status_code=400, detail="Se requiere 'order_id', 'inst_template' y 'params'")
    is_cover = data.get("is_cover", True)
    client = _get_tracksolid_client()
    return client.send_instruction(imei_val, order_id, inst_template, params_list, is_cover)


class UtilidadesConsultaRequest(BaseModel):
    imei: str
    plataforma: str


def _normalize_plataforma_utilidades(plataforma: str) -> str:
    p = str(plataforma or "").strip().lower()
    if p in ("iop", "iopsgps"):
        return "iop"
    if p in ("tracksolid", "tracksolidpro", "track"):
        return "tracksolid"
    return p


def _extract_digits(value: str) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())


def _extract_sim_and_account(dispositivo: dict, plataforma: str) -> tuple[str, str, str]:
    cuenta = ""
    cliente = ""
    sim = ""

    if plataforma == "tracksolid":
        cuenta = str(dispositivo.get("account") or dispositivo.get("_account") or "")
        cliente = str(dispositivo.get("customerName") or dispositivo.get("userName") or "")
        sim = _extract_digits(dispositivo.get("sim") or dispositivo.get("simNum") or "")
    else:
        account = dispositivo.get("account") if isinstance(dispositivo.get("account"), dict) else {}
        brief = dispositivo.get("deviceBrief") if isinstance(dispositivo.get("deviceBrief"), dict) else {}
        cuenta = str(account.get("accountName") or dispositivo.get("account") or dispositivo.get("accountId") or "")
        cliente = str(account.get("userName") or dispositivo.get("customerName") or "")
        sim = _extract_digits(brief.get("deviceMobile") or dispositivo.get("sim") or dispositivo.get("simNum") or "")

    return cuenta, cliente, sim


@app.get("/api/plataformas/dispositivo-resumen/{imei_val}")
def resumen_dispositivo_plataforma(imei_val: str, plataforma: str = Query(...)):
    """Busca el dispositivo (mismo método que /api/plataformas/buscar) y regresa
    sim/cuenta/cliente ya extraídos y normalizados entre IOP y Tracksolid,
    para consumo del bot."""
    plat = _normalize_plataforma_utilidades(plataforma)
    try:
        if plat == "iop":
            if not os.getenv("IOPGPS_APPID"):
                raise HTTPException(status_code=400, detail="Credenciales IOP no configuradas en .env")
            devices = _get_iop_client().search_devices(imei_val)
        elif plat == "tracksolid":
            if not os.getenv("TRACKSOLID_APP_KEY"):
                raise HTTPException(status_code=400, detail="Credenciales Tracksolid no configuradas en .env")
            devices = _get_tracksolid_client().search_devices(imei_val)
        else:
            raise HTTPException(status_code=400, detail="Plataforma no soportada. Usa 'iop' o 'tracksolid'")

        if not devices:
            raise HTTPException(status_code=404, detail="Dispositivo no encontrado")

        cuenta, cliente, sim = _extract_sim_and_account(devices[0], plat)
        return {"plataforma": plat, "sim": sim, "cuenta": cuenta, "cliente": cliente}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def _extract_campos_utilidades(dispositivo: dict, plataforma: str) -> dict:
    if plataforma == "tracksolid":
        account_val = str(dispositivo.get("account") or "")
        customer_val = str(dispositivo.get("customerName") or "")
        sim_val = _extract_digits(dispositivo.get("sim") or dispositivo.get("simNum") or "")
        return {
            "deaccount": account_val,
            "accountName": customer_val,
            "userName": customer_val,
            "deviceMobile": sim_val,
        }

    account = dispositivo.get("account") if isinstance(dispositivo.get("account"), dict) else {}
    brief = dispositivo.get("deviceBrief") if isinstance(dispositivo.get("deviceBrief"), dict) else {}
    account_name = str(account.get("accountName") or "")
    user_name = str(account.get("userName") or "")
    mobile = _extract_digits(brief.get("deviceMobile") or dispositivo.get("sim") or dispositivo.get("simNum") or "")

    return {
        "deaccount": account_name,
        "accountName": account_name,
        "userName": user_name,
        "deviceMobile": mobile,
    }


@app.get("/api/utilidades/plataformas")
def utilidades_plataformas():
    return {
        "plataformas": [
            {"label": "IOP", "value": "IOP"},
            {"label": "Tracksolid", "value": "TRACKSOLID"},
        ]
    }


@app.get("/api/utilidades/sims/details")
def utilidades_sims_details(identifiers: str = Query(..., min_length=6)):
    identifier = _extract_digits(identifiers)
    if len(identifier) < 6:
        raise HTTPException(status_code=400, detail="Identificador de SIM invalido")

    sim_api_client = os.getenv("SIMPRO_API_CLIENT", "").strip()
    sim_api_key = os.getenv("SIMPRO_API_KEY", "").strip()
    sim_base = os.getenv("SIMPRO_BASE_URL", "https://simpro4.wirelesslogic.com").strip().rstrip("/")

    if not sim_api_client or not sim_api_key:
        raise HTTPException(status_code=400, detail="Faltan credenciales SIMPRO_API_CLIENT y SIMPRO_API_KEY en el entorno")

    try:
        sim_url = f"{sim_base}/api/v3/sims/details"
        sim_resp = _requests.get(
            sim_url,
            params={"identifiers": identifier},
            headers={
                "x-api-client": sim_api_client,
                "x-api-key": sim_api_key,
            },
            timeout=20,
        )
        if not sim_resp.ok:
            raise HTTPException(status_code=sim_resp.status_code, detail=f"SIM details HTTP {sim_resp.status_code}")

        payload = sim_resp.json()
        first = payload[0] if isinstance(payload, list) and payload else {}
        active_connection = first.get("active_connection") if isinstance(first, dict) and isinstance(first.get("active_connection"), dict) else {}

        return {
            "identifiers": identifier,
            "items": payload if isinstance(payload, list) else [],
            "iccid": str(first.get("iccid") or "") if isinstance(first, dict) else "",
            "imei": str(first.get("imei") or "") if isinstance(first, dict) else "",
            "activation_date": str(active_connection.get("activation_date") or ""),
            "contract_end_date": str(active_connection.get("contract_end_date") or ""),
            "cancellation_date": str(active_connection.get("cancellation_date") or ""),
            "customer_status": _simpro_status_ident(active_connection.get("customer_status")),
            "workflow_status": _simpro_status_ident(active_connection.get("workflow_status")),
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"No se pudo consultar SIM details: {e}")


def _simpro_creds() -> tuple[str, dict]:
    sim_api_client = os.getenv("SIMPRO_API_CLIENT", "").strip()
    sim_api_key = os.getenv("SIMPRO_API_KEY", "").strip()
    sim_base = os.getenv("SIMPRO_BASE_URL", "https://simpro4.wirelesslogic.com").strip().rstrip("/")
    if not sim_api_client or not sim_api_key:
        raise HTTPException(status_code=400, detail="Faltan credenciales SIMPRO_API_CLIENT y SIMPRO_API_KEY en el entorno")
    return sim_base, {"x-api-client": sim_api_client, "x-api-key": sim_api_key}


def _simpro_get(path: str, params: dict):
    sim_base, headers = _simpro_creds()
    resp = _requests.get(f"{sim_base}{path}", params=params, headers=headers, timeout=30)
    if not resp.ok:
        raise HTTPException(status_code=resp.status_code, detail=f"SIMPRO {path} HTTP {resp.status_code}")
    return resp.json()


def _simpro_iter_sims():
    """Todos los SIM de SIMPRO. `/api/v3/sims` topa `limit` en 2000 y `offset` lo
    ignora: la única paginación real es `page` con un limit chico. Se recorre
    hasta que SIMPRO responde `error` (página fuera de rango) o una página corta."""
    limit = 1000
    page = 1
    while page <= 500:
        resp = _simpro_get("/api/v3/sims", {"page": page, "limit": limit})
        if isinstance(resp, dict) and resp.get("error"):
            break
        items = resp.get("sims") if isinstance(resp, dict) else (resp if isinstance(resp, list) else [])
        items = items or []
        if not items:
            break
        for s in items:
            yield s
        if len(items) < limit:
            break
        page += 1


def _simpro_write(method: str, path: str, body):
    """POST/PATCH contra SIMPRO (bars, tariff-holiday, cancel, custom-fields...).
    Devuelve el JSON de respuesta o {'raw': texto} si no es JSON."""
    sim_base, headers = _simpro_creds()
    resp = _requests.request(method, f"{sim_base}{path}", json=body, headers=headers, timeout=30)
    if not resp.ok:
        raise HTTPException(status_code=resp.status_code, detail=f"SIMPRO {path} HTTP {resp.status_code}: {resp.text[:300]}")
    try:
        return resp.json()
    except Exception:
        return {"raw": resp.text}


def _simpro_status_ident(value) -> str:
    """customer_status / workflow_status vienen como {'ident': 'Live'} (o str)."""
    if isinstance(value, dict):
        return str(value.get("ident") or "")
    return str(value or "")


def _chunked(seq: list, size: int):
    for i in range(0, len(seq), size):
        yield seq[i:i + size]


@app.post("/api/utilidades/sims/importar")
def importar_sims_simpro():
    """Carga inicial: trae TODOS los SIMs de SIMPRO y los inserta como borrador en
    consultas_sim (campos que SIMPRO no conoce, como plataforma IOP/Tracksolid,
    quedan vacios a proposito para que el usuario los complete). Es re-ejecutable:
    lo que ya existe (por device_mobile o iccid) se omite, no duplica."""
    todos = list(_simpro_iter_sims())

    identificadores = []
    vistos = set()
    for item in todos:
        if not isinstance(item, dict):
            continue
        ident = str(item.get("iccid") or "").strip() or _extract_digits(item.get("msisdn") or "")
        if ident and ident not in vistos:
            vistos.add(ident)
            identificadores.append(ident)

    if not identificadores:
        return {"importados": 0, "omitidos": 0, "total_simpro": len(todos)}

    detalles = []
    for lote in _chunked(identificadores, 30):
        data = _simpro_get("/api/v3/sims/details", {"identifiers": ",".join(lote)})
        if isinstance(data, list):
            detalles.extend(data)

    db = _get_db()
    cursor = db.cursor()

    importados = 0
    omitidos = 0

    for det in detalles:
        if not isinstance(det, dict):
            continue

        iccid = str(det.get("iccid") or "").strip()
        imei = _extract_digits(det.get("imei") or "")
        active_conn = det.get("active_connection") if isinstance(det.get("active_connection"), dict) else {}
        device_mobile = _extract_digits(active_conn.get("msisdn") or "")
        if not device_mobile:
            origen = next((m for m in todos if str(m.get("iccid") or "") == iccid), None)
            device_mobile = _extract_digits((origen or {}).get("msisdn") or "")

        if not device_mobile and not iccid:
            continue

        cursor.execute(
            "SELECT id FROM consultas_sim WHERE (device_mobile=%s AND device_mobile<>'') OR (iccid=%s AND iccid<>'') LIMIT 1",
            (device_mobile, iccid)
        )
        if cursor.fetchone():
            omitidos += 1
            continue

        billing_account = det.get("billing_account") if isinstance(det.get("billing_account"), dict) else {}
        deaccount = str(det.get("custom_field1") or "").strip()
        account_name = str(billing_account.get("name") or "").strip()
        activation_date = str(active_conn.get("activation_date") or "")
        vigencia_sim = str(active_conn.get("contract_end_date") or "")

        cursor.execute(
            """INSERT INTO consultas_sim
               (tipo, activation_date, deaccount, account_name, plataforma,
                imei, iccid, device_mobile, vigencia_sim)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            ("activacion", activation_date, deaccount, account_name, "",
             imei, iccid, device_mobile, vigencia_sim)
        )
        importados += 1

    db.commit()
    cursor.close()
    db.close()

    return {"importados": importados, "omitidos": omitidos, "total_simpro": len(todos)}


@app.post("/api/utilidades/consulta-imei")
def utilidades_consulta_imei(payload: UtilidadesConsultaRequest):
    imei = _extract_digits(payload.imei)
    plataforma = _normalize_plataforma_utilidades(payload.plataforma)

    if len(imei) < 6:
        raise HTTPException(status_code=400, detail="IMEI invalido")
    if plataforma not in ("iop", "tracksolid"):
        raise HTTPException(status_code=400, detail="Plataforma no soportada. Usa IOP o TRACKSOLID.")

    base_detail = detalle_dispositivo_plataforma(imei, plataforma=plataforma)
    dispositivo = base_detail.get("dispositivo")
    if isinstance(dispositivo, list):
        dispositivo = dispositivo[0] if dispositivo else {}
    if not isinstance(dispositivo, dict):
        dispositivo = {}

    campos = _extract_campos_utilidades(dispositivo, plataforma)
    cuenta = campos.get("deaccount") or ""
    cliente = campos.get("accountName") or ""
    user_name = campos.get("userName") or ""
    sim = campos.get("deviceMobile") or ""

    sim_error = None
    sim_payload = None
    iccid = ""
    activation_date = ""

    sim_api_client = os.getenv("SIMPRO_API_CLIENT", "").strip()
    sim_api_key = os.getenv("SIMPRO_API_KEY", "").strip()
    sim_base = os.getenv("SIMPRO_BASE_URL", "https://simpro4.wirelesslogic.com").strip().rstrip("/")

    if sim:
        if sim_api_client and sim_api_key:
            try:
                sim_url = f"{sim_base}/api/v3/sims/details"
                sim_resp = _requests.get(
                    sim_url,
                    params={"identifiers": sim},
                    headers={
                        "x-api-client": sim_api_client,
                        "x-api-key": sim_api_key,
                    },
                    timeout=20,
                )
                if not sim_resp.ok:
                    raise Exception(f"HTTP {sim_resp.status_code}")
                sim_payload = sim_resp.json()
                first = sim_payload[0] if isinstance(sim_payload, list) and sim_payload else {}
                if isinstance(first, dict):
                    iccid = str(first.get("iccid") or "")
                    active_connection = first.get("active_connection") if isinstance(first.get("active_connection"), dict) else {}
                    activation_date = str(active_connection.get("activation_date") or "")
            except Exception as e:
                sim_error = f"No se pudo consultar SIM details: {e}"
        else:
            sim_error = "Faltan credenciales SIMPRO_API_CLIENT y SIMPRO_API_KEY en el entorno"

    return {
        "imei": imei,
        "plataforma": "TRACKSOLID" if plataforma == "tracksolid" else "IOP",
        "deaccount": cuenta,
        "accountName": cliente,
        "userName": user_name,
        "deviceMobile": sim,
        "cuenta_plataforma": cuenta,
        "nombre_cliente": cliente,
        "sim": sim,
        "iccid": iccid,
        "activation_date": activation_date,
        "dispositivo": dispositivo,
        "sim_details": sim_payload,
        "plataforma_error": None,
        "sim_error": sim_error,
    }


# ── consultas_sim ────────────────────────────────────────────────────────────

class ConsultaSimRecord(BaseModel):
    tipo: str = "activacion"
    activation_date: str = ""
    deaccount: str = ""
    account_name: str = ""
    plataforma: str = ""
    imei: str = ""
    iccid: str = ""
    device_mobile: str = ""
    vigencia_sim: str = ""
    tecnico: str = ""
    num_cliente: str = ""
    comentarios: str = ""


def _get_db():
    return get_db_connection()


def _consultas_sim_imei_exists(cursor, imei: str, exclude_id: int | None = None):
    imei_clean = str(imei or "").strip()
    if not imei_clean:
        return None

    query = "SELECT id FROM consultas_sim WHERE imei=%s"
    params = [imei_clean]
    if exclude_id is not None:
        query += " AND id<>%s"
        params.append(exclude_id)
    query += " LIMIT 1"
    cursor.execute(query, params)
    return cursor.fetchone()


@app.get("/api/utilidades/consultas-sim")
def list_consultas_sim(
    page: int = Query(1, ge=1),
    size: int = Query(10, ge=1, le=100),
    tipo: str | None = Query(None),
    activation_date: str | None = Query(None),
    activation_date_from: str | None = Query(None, description="Filtra activation_date >= YYYY-MM-DD"),
    activation_date_to: str | None = Query(None, description="Filtra activation_date <= YYYY-MM-DD"),
    deaccount: str | None = Query(None),
    account_name: str | None = Query(None),
    plataforma: str | None = Query(None),
    imei: str | None = Query(None),
    iccid: str | None = Query(None),
    device_mobile: str | None = Query(None),
    vigencia_sim: str | None = Query(None),
    estado_simpro: str | None = Query(None, description="'activos' oculta bajas, 'baja' muestra solo cancelados/cesados, vacío = todos"),
    imei_lock: str | None = Query(None, description="'1' solo bloqueados por equipo, '0' solo sin bloqueo"),
    salud: str | None = Query(None, description="ok | sin_conexion | sin_trafico | bloqueado | suspendido | baja | desconocido"),
    sort_field: str | None = Query(None),
    sort_order: int | None = Query(None, description="1 ascendente, -1 descendente"),
):
    db = _get_db()
    cursor = db.cursor(dictionary=True)
    offset = (page - 1) * size
    conditions = []
    values = []

    def add_like(column: str, value: str | None):
        if value is None:
            return
        cleaned = str(value).strip()
        if not cleaned:
            return
        conditions.append(f"{column} LIKE %s")
        values.append(f"%{cleaned}%")

    def add_vigencia_sim_range(value: str | None):
        cleaned = str(value or "").strip()
        if cleaned != "vencidos_7_dias":
            return False
        limite = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d")
        conditions.append("vigencia_sim <> '' AND LEFT(vigencia_sim, 10) <= %s")
        values.append(limite)
        return True

    desde = str(activation_date_from or "").strip()
    hasta = str(activation_date_to or "").strip()
    if desde or hasta:
        if desde:
            conditions.append("activation_date <> '' AND LEFT(activation_date, 10) >= %s")
            values.append(desde)
        if hasta:
            conditions.append("activation_date <> '' AND LEFT(activation_date, 10) <= %s")
            values.append(hasta)
    else:
        add_like("activation_date", activation_date)
    add_like("deaccount", deaccount)
    add_like("account_name", account_name)
    add_like("plataforma", plataforma)
    add_like("imei", imei)
    add_like("iccid", iccid)
    add_like("device_mobile", device_mobile)
    if not add_vigencia_sim_range(vigencia_sim):
        add_like("vigencia_sim", vigencia_sim)

    _baja_ident = "'ceased','cancelled','canceled','terminated','stopped'"
    _es_baja = f"(tipo = 'cancelado' OR LOWER(sim_customer_status) IN ({_baja_ident}))"
    if (estado_simpro or "").strip() == "activos":
        conditions.append(f"NOT {_es_baja}")
    elif (estado_simpro or "").strip() == "baja":
        conditions.append(_es_baja)

    _lock = str(imei_lock or "").strip()
    if _lock == "1":
        conditions.append("imei_lock = 1")
    elif _lock == "0":
        conditions.append("(imei_lock = 0 OR imei_lock IS NULL)")

    _salud = str(salud or "").strip().lower()
    if _salud in ("ok", "sin_conexion", "sin_trafico", "bloqueado", "suspendido", "baja", "desconocido"):
        conditions.append("salud = %s")
        values.append(_salud)

    # Desglose por tipo: se calcula con TODOS los filtros menos el propio
    # filtro de tipo, para que el contador muestre siempre el panorama
    # completo (ACTIVOS, RENOVADOS, CANCELADOS, DESINSTALADOS, REUTILIZADOS)
    # aunque estés viendo solo uno.
    base_conditions = list(conditions)
    base_values = list(values)
    base_where = f" WHERE {' AND '.join(base_conditions)}" if base_conditions else ""
    cursor.execute(
        f"SELECT tipo, COUNT(*) AS n FROM consultas_sim{base_where} GROUP BY tipo",
        base_values,
    )
    counts_by_tipo = {r["tipo"] or "": r["n"] for r in cursor.fetchall()}

    cleaned_tipo = str(tipo or "").strip()
    if cleaned_tipo:
        conditions.append("tipo = %s")
        values.append(cleaned_tipo)

    where_sql = f" WHERE {' AND '.join(conditions)}" if conditions else ""

    cursor.execute(f"SELECT COUNT(*) AS total FROM consultas_sim{where_sql}", values)
    total = cursor.fetchone()["total"]

    columnas_ordenables = {
        'tipo': 'tipo', 'activation_date': 'activation_date', 'deaccount': 'deaccount',
        'accountName': 'account_name', 'plataforma': 'plataforma', 'imei': 'imei',
        'iccid': 'iccid', 'deviceMobile': 'device_mobile', 'vigencia_sim': 'vigencia_sim',
        'tecnico': 'tecnico', 'num_cliente': 'num_cliente',
    }
    columna_sort = columnas_ordenables.get(sort_field)
    if columna_sort:
        direccion = 'ASC' if sort_order == 1 else 'DESC'
        order_sql = f"{columna_sort} {direccion}, creado_en DESC"
    else:
        order_sql = "activation_date DESC, creado_en DESC"

    query_values = list(values) + [size, offset]
    cursor.execute(
        f"SELECT * FROM consultas_sim{where_sql} ORDER BY {order_sql} LIMIT %s OFFSET %s",
        query_values
    )
    rows = cursor.fetchall()
    cursor.close()
    db.close()
    rows = [_serialize_consulta_sim(row) for row in rows]
    return {"total": total, "page": page, "size": size, "items": rows, "counts_by_tipo": counts_by_tipo}


@app.post("/api/utilidades/consultas-sim", status_code=201)
def save_consulta_sim(record: ConsultaSimRecord):
    required = {
        "tipo": record.tipo,
        "activation_date": record.activation_date,
        "deaccount": record.deaccount,
        "account_name": record.account_name,
        "plataforma": record.plataforma,
        "iccid": record.iccid,
        "vigencia_sim": record.vigencia_sim,
    }
    missing = [k for k, v in required.items() if not str(v or "").strip()]
    if missing:
        raise HTTPException(status_code=400, detail=f"Datos incompletos: {', '.join(missing)}")

    imei_clean = str(record.imei or "").strip()
    sim_clean = str(record.device_mobile or "").strip()
    if not imei_clean and not sim_clean:
        raise HTTPException(status_code=400, detail="Debes proporcionar IMEI o SIM ESPAÑOL")

    db = _get_db()
    cursor = db.cursor()
    if _consultas_sim_imei_exists(cursor, imei_clean):
        cursor.close()
        db.close()
        raise HTTPException(status_code=409, detail="Ya existe un registro con ese IMEI")
    cursor.execute(
        """INSERT INTO consultas_sim
           (tipo, activation_date, deaccount, account_name, plataforma,
            imei, iccid, device_mobile, vigencia_sim, tecnico, num_cliente, comentarios)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
        (
            record.tipo,
            record.activation_date,
            record.deaccount,
            record.account_name,
            record.plataforma,
            imei_clean,
            record.iccid,
            sim_clean,
            record.vigencia_sim,
            record.tecnico,
            record.num_cliente,
            record.comentarios,
        )
    )
    new_id = cursor.lastrowid
    db.commit()
    cursor.close()
    db.close()
    return {"id": new_id, "message": "Guardado"}


@app.put("/api/utilidades/consultas-sim/{record_id}")
def update_consulta_sim(record_id: int, record: ConsultaSimRecord):
    required = {
        "tipo": record.tipo,
        "activation_date": record.activation_date,
        "deaccount": record.deaccount,
        "account_name": record.account_name,
        "plataforma": record.plataforma,
        "iccid": record.iccid,
        "vigencia_sim": record.vigencia_sim,
    }
    missing = [k for k, v in required.items() if not str(v or "").strip()]
    if missing:
        raise HTTPException(status_code=400, detail=f"Datos incompletos: {', '.join(missing)}")

    imei_clean = str(record.imei or "").strip()
    sim_clean = str(record.device_mobile or "").strip()
    if not imei_clean and not sim_clean:
        raise HTTPException(status_code=400, detail="Debes proporcionar IMEI o SIM ESPAÑOL")

    db = _get_db()
    cursor = db.cursor()
    if _consultas_sim_imei_exists(cursor, imei_clean, exclude_id=record_id):
        cursor.close()
        db.close()
        raise HTTPException(status_code=409, detail="Ya existe otro registro con ese IMEI")
    cursor.execute(
        """UPDATE consultas_sim
           SET tipo=%s, activation_date=%s, deaccount=%s, account_name=%s, plataforma=%s,
               imei=%s, iccid=%s, device_mobile=%s, vigencia_sim=%s,
               tecnico=%s, num_cliente=%s, comentarios=%s
           WHERE id=%s""",
        (
            record.tipo,
            record.activation_date,
            record.deaccount,
            record.account_name,
            record.plataforma,
            imei_clean,
            record.iccid,
            sim_clean,
            record.vigencia_sim,
            record.tecnico,
            record.num_cliente,
            record.comentarios,
            record_id,
        )
    )
    db.commit()
    changed = cursor.rowcount
    cursor.close()
    db.close()
    if changed == 0:
        raise HTTPException(status_code=404, detail="Registro no encontrado")
    return {"id": record_id, "message": "Actualizado"}


@app.on_event("startup")
def _consultas_sim_columnas_simpro():
    """Columnas para estado SIMPRO, suspensión temporal, consumo y bloqueo por
    equipo (Utilidades / SIM ESPAÑOL), más la bitácora de acciones. La tabla
    base se creó a mano; aquí solo se agregan las columnas/tablas nuevas, cada
    DDL protegido por si ya existe."""
    db = _get_db()
    cursor = db.cursor()
    for ddl in (
        "ALTER TABLE consultas_sim ADD COLUMN sim_state VARCHAR(50) NULL",
        "ALTER TABLE consultas_sim ADD COLUMN sim_customer_status VARCHAR(50) NULL",
        "ALTER TABLE consultas_sim ADD COLUMN suspendido_desde DATETIME NULL",
        "ALTER TABLE consultas_sim ADD COLUMN verificado_en DATETIME NULL",
        "ALTER TABLE consultas_sim ADD COLUMN data_usage_mb DECIMAL(12,2) NULL",
        "ALTER TABLE consultas_sim ADD COLUMN sin_trafico TINYINT(1) NULL",
        "ALTER TABLE consultas_sim ADD COLUMN usage_verificado_en DATETIME NULL",
        # Bloqueo por equipo y reconciliación con la red.
        "ALTER TABLE consultas_sim ADD COLUMN imei_lock TINYINT(1) NULL",
        "ALTER TABLE consultas_sim ADD COLUMN imei_lock_imei VARCHAR(20) NULL",
        "ALTER TABLE consultas_sim ADD COLUMN bar_full TINYINT(1) NULL",
        "ALTER TABLE consultas_sim ADD COLUMN network_imei VARCHAR(20) NULL",
        "ALTER TABLE consultas_sim ADD COLUMN last_seen VARCHAR(40) NULL",
        # Conectividad real (de sims/usage) + salud derivada.
        "ALTER TABLE consultas_sim ADD COLUMN in_session TINYINT(1) NULL",
        "ALTER TABLE consultas_sim ADD COLUMN salud VARCHAR(20) NULL",
        # Datos que solo viven en el Excel "SIM ESPAÑOL" (no en SIMPRO).
        "ALTER TABLE consultas_sim ADD COLUMN tecnico VARCHAR(120) NULL",
        "ALTER TABLE consultas_sim ADD COLUMN num_cliente VARCHAR(60) NULL",
        "ALTER TABLE consultas_sim ADD COLUMN comentarios TEXT NULL",
        # Bitácora de acciones SIMPRO (auditoría).
        """CREATE TABLE IF NOT EXISTS consultas_sim_eventos (
             id INT AUTO_INCREMENT PRIMARY KEY,
             consulta_sim_id INT NOT NULL,
             accion VARCHAR(40) NOT NULL,
             detalle TEXT NULL,
             resultado TEXT NULL,
             ok TINYINT(1) NOT NULL DEFAULT 1,
             usuario VARCHAR(80) NULL,
             creado_en DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
             INDEX ix_cse_consulta (consulta_sim_id)
           )""",
    ):
        try:
            cursor.execute(ddl)
        except Exception:
            pass
    db.commit()
    cursor.close()
    db.close()


def _consulta_sim_identifier(row: dict) -> str:
    """Identificador para SIMPRO: ICCID de preferencia, si no el MSISDN."""
    return str(row.get("iccid") or "").strip() or _extract_digits(row.get("device_mobile") or "")


def _evento_sim(record_id: int, accion: str, detalle="", resultado="", ok: bool = True,
                usuario: str | None = None):
    """Registra una acción SIMPRO en la bitácora. Best-effort: nunca tumba la
    operación principal."""
    try:
        db = _get_db()
        cur = db.cursor()
        det = detalle if isinstance(detalle, str) else json.dumps(detalle, default=str)[:4000]
        res = resultado if isinstance(resultado, str) else json.dumps(resultado, default=str)[:4000]
        cur.execute(
            """INSERT INTO consultas_sim_eventos
               (consulta_sim_id, accion, detalle, resultado, ok, usuario)
               VALUES (%s, %s, %s, %s, %s, %s)""",
            (record_id, accion, str(det)[:4000], str(res)[:4000], 1 if ok else 0, usuario),
        )
        db.commit()
        cur.close(); db.close()
    except Exception:
        pass


def _simpro_request_number(res):
    """SIMPRO devuelve `[{"request_number": N}]` (lista) o a veces el objeto
    suelto. Extrae N o None."""
    if isinstance(res, list) and res and isinstance(res[0], dict):
        return res[0].get("request_number")
    if isinstance(res, dict):
        return res.get("request_number")
    return None


def _imei_core(v) -> str:
    """Primeros 14 dígitos (TAC + número de serie). Permite comparar un IMEI de
    15 díg (con dígito Luhn) contra el IMEISV de 16 díg que reporta la red
    (14 + 2 de software version)."""
    return _extract_digits(v)[:14]


def _simpro_one_detail(identifier: str) -> dict:
    """`sims/details` para un identificador; devuelve el dict o {}."""
    ident = str(identifier or "").strip()
    if not ident:
        return {}
    try:
        data = _simpro_get("/api/v3/sims/details", {"identifiers": ident})
    except HTTPException:
        return {}
    if isinstance(data, list) and data:
        for d in data:
            if str(d.get("iccid") or "") == ident or _extract_digits(
                (d.get("active_connection") or {}).get("msisdn") or ""
            ) == _extract_digits(ident):
                return d
        return data[0]
    return data if isinstance(data, dict) else {}


def _simpro_detail_parse(d: dict) -> dict:
    """Normaliza un item de `sims/details`. `imei_lock`/`bar_full` = None cuando
    SIMPRO no reporta el dato (campo ausente)."""
    d = d if isinstance(d, dict) else {}
    active = d.get("active_connection") if isinstance(d.get("active_connection"), dict) else {}
    billing = d.get("billing_account") if isinstance(d.get("billing_account"), dict) else {}

    # IMEI que SIMPRO ve en la red (para reconciliar y para la guardia pre-lock).
    equipment = d.get("equipment") if isinstance(d.get("equipment"), dict) else {}
    network_imei = (_extract_digits(d.get("imei") or "")
                    or _extract_digits(active.get("imei") or "")
                    or _extract_digits(equipment.get("imei") or ""))

    # Bloqueo por equipo: SIMPRO NO expone el lock "armado pero sin disparar".
    # El único estado observable es cuando SE DISPARÓ: customer_status pasa a
    # `locked_due_to_imei_change`. Fuera de eso, no hay asociación que reportar.
    cs_raw = _simpro_status_ident(active.get("customer_status"))
    triggered = cs_raw.strip().lower() == "locked_due_to_imei_change"
    lock_val = triggered
    lock_imei = network_imei if triggered else ""

    # Barra total (suspensión). `bars` suele ser lista de {name/bar_name, active/state}.
    bar_full = None
    bars = active.get("bars") if isinstance(active.get("bars"), list) else d.get("bars") if isinstance(d.get("bars"), list) else None
    if bars is not None:
        bar_full = False
        for b in bars:
            if not isinstance(b, dict):
                continue
            name = str(b.get("bar_name") or b.get("name") or b.get("ident") or "").lower()
            on = b.get("active")
            if on is None:
                on = b.get("required_state")
            if on is None:
                on = str(b.get("state") or "").lower() in ("active", "applied", "on", "true")
            if ("full" in name) and bool(on):
                bar_full = True
                break

    cs = cs_raw
    ws = _simpro_status_ident(active.get("workflow_status"))
    in_session = active.get("in_current_session")
    if in_session is None:
        in_session = d.get("in_current_session")
    return {
        "customer_status": cs,
        "workflow_status": ws,
        "contract_end_date": str(active.get("contract_end_date") or ""),
        "activation_date": str(active.get("activation_date") or ""),
        "iccid": str(d.get("iccid") or ""),
        "msisdn": _extract_digits(active.get("msisdn") or d.get("msisdn") or ""),
        "network_imei": network_imei,
        "imei_lock": lock_val,
        "imei_lock_imei": lock_imei,
        "imei_lock_triggered": triggered,
        "bar_full": bar_full,
        "last_seen": str(active.get("last_seen") or d.get("last_seen") or ""),
        "in_current_session": bool(in_session) if in_session is not None else None,
        "billing_name": str(billing.get("name") or ""),
        "custom_field1": str(d.get("custom_field1") or ""),
    }


def _minutos_desde(last_seen: str) -> float | None:
    """Minutos transcurridos desde `last_seen`. None si no se puede interpretar."""
    s = str(last_seen or "").strip()
    if not s:
        return None
    for raw, fmt in ((s[:19], "%Y-%m-%dT%H:%M:%S"), (s[:19], "%Y-%m-%d %H:%M:%S"),
                     (s[:19], "%d/%m/%Y %H:%M:%S"), (s[:10], "%Y-%m-%d")):
        try:
            dt = datetime.strptime(raw, fmt)
            return (datetime.now() - dt).total_seconds() / 60.0
        except ValueError:
            continue
    return None


def _visto_reciente(last_seen: str, horas: int = 24) -> bool | None:
    """True si `last_seen` es de las últimas `horas`. None si no se puede
    interpretar (o viene vacío)."""
    s = str(last_seen or "").strip()
    if not s:
        return None
    for raw, fmt in ((s[:19], "%Y-%m-%dT%H:%M:%S"), (s[:19], "%Y-%m-%d %H:%M:%S"),
                     (s[:19], "%d/%m/%Y %H:%M:%S"), (s[:10], "%Y-%m-%d")):
        try:
            dt = datetime.strptime(raw, fmt)
            return (datetime.now() - dt) <= timedelta(hours=horas)
        except ValueError:
            continue
    return None


_HORAS_SIN_CONEXION = 48


def _derivar_salud(customer_status: str, sim_state: str | None,
                   last_seen: str | None, in_session, sin_trafico) -> str:
    """Estado real del SIM combinando contrato + conectividad. `customer_status`
    solo dice el estado contractual; un SIM 'active' puede no pasar tráfico."""
    cs = str(customer_status or "").strip().lower()
    ss = str(sim_state or "").strip().lower()
    if ss == "bloqueado_imei" or cs == "locked_due_to_imei_change":
        return "bloqueado"
    if cs in {"ceased", "cancelled", "canceled", "terminated", "stopped"}:
        return "baja"
    if ss in ("suspendido_temporal", "cancelacion_programada"):
        return "suspendido"
    if in_session:
        return "ok"
    mins = _minutos_desde(last_seen)
    if mins is not None and mins > _HORAS_SIN_CONEXION * 60:
        return "sin_conexion"
    if sin_trafico:
        return "sin_trafico"
    if mins is None and in_session is None:
        return "desconocido"
    return "ok"


def _usage_de_simpro(iccid: str) -> dict:
    """sims/usage de un ICCID → {last_seen, in_session, data_usage_mb, sin_trafico}."""
    out = {"last_seen": "", "in_session": None, "data_usage_mb": None, "sin_trafico": None}
    if not iccid:
        return out
    try:
        data = _simpro_get("/api/v3/sims/usage", {"iccid": iccid})
    except HTTPException:
        return out
    sims = data.get("sims") if isinstance(data, dict) else None
    info = (sims or [{}])[0] if isinstance(sims, list) else {}

    def _num(v):
        try:
            return float(v or 0)
        except (TypeError, ValueError):
            return 0.0

    b = _num(info.get("month_to_date_bytes_up")) + _num(info.get("month_to_date_bytes_down"))
    ics = info.get("in_current_session")
    out["last_seen"] = str(info.get("last_seen") or "")
    out["in_session"] = bool(ics) if ics is not None else None
    out["data_usage_mb"] = round(b / (1024 * 1024), 2)
    out["sin_trafico"] = 1 if (b == 0 and not ics) else 0
    return out


def _derivar_sim_state(parsed: dict, actual: str | None) -> str | None:
    """Estado de UI derivado de la verdad de SIMPRO. Devuelve None cuando no hay
    señal suficiente y hay que dejar el valor actual sin tocar."""
    cs = str(parsed.get("customer_status") or "").strip().lower()
    ws = str(parsed.get("workflow_status") or "").strip().lower()
    if cs == "locked_due_to_imei_change":
        return "bloqueado_imei"
    if cs in {"ceased", "cancelled", "canceled", "terminated", "stopped"}:
        return "baja"
    if "cancel" in ws:
        return "cancelacion_programada"
    bar = parsed.get("bar_full")
    if bar is True:
        return "suspendido_temporal"
    if bar is False:
        return "activo"
    return None  # desconocido: no clobbear


_CONSULTA_SIM_INCOMPLETO_SQL = (
    "iccid <> '' AND (activation_date='' OR vigencia_sim='' OR deaccount='' "
    "OR account_name='' OR plataforma='')"
)


@app.post("/api/utilidades/consultas-sim/completar-datos")
def completar_datos_consultas_sim(data: dict = Body(default={})):
    """Relleno masivo manual (botón). Toma registros incompletos con ICCID,
    consulta SIMPRO sims/details en lotes de 30, y llena SOLO los campos
    vacíos: activación, vigencia, usuario (custom_field1), cliente
    (billing_account), IMEI, estado. La plataforma se deduce cruzando el
    IMEI contra reportes_servicio. Re-ejecutable: procesa en tandas de
    `max_registros` (800 por defecto)."""
    max_registros = max(1, min(int(data.get("max_registros") or 800), 2000))
    db = _get_db()
    cursor = db.cursor(dictionary=True)
    cursor.execute(
        f"SELECT * FROM consultas_sim WHERE {_CONSULTA_SIM_INCOMPLETO_SQL} ORDER BY id DESC LIMIT %s",
        (max_registros,),
    )
    pendientes = cursor.fetchall()
    if not pendientes:
        cursor.close(); db.close()
        return {"procesados": 0, "actualizados": 0, "restantes": 0}

    por_iccid = {r["iccid"]: r for r in pendientes}
    iccids = list(por_iccid)

    detalles = {}
    for i in range(0, len(iccids), 30):
        lote = iccids[i:i + 30]
        try:
            resp = _simpro_get("/api/v3/sims/details", {"identifiers": ",".join(lote)})
        except HTTPException:
            continue
        for d in (resp if isinstance(resp, list) else []):
            ic = str(d.get("iccid") or "")
            if ic:
                detalles[ic] = d

    def _vacio(v):
        return not str(v or "").strip()

    upd = db.cursor()
    actualizados = 0
    for ic, row in por_iccid.items():
        cambios = {}
        d = detalles.get(ic)
        if d:
            active = d.get("active_connection") if isinstance(d.get("active_connection"), dict) else {}
            billing = d.get("billing_account") if isinstance(d.get("billing_account"), dict) else {}
            candidatos = {
                "activation_date": str(active.get("activation_date") or ""),
                "vigencia_sim": str(active.get("contract_end_date") or ""),
                "deaccount": str(d.get("custom_field1") or ""),
                "account_name": str(billing.get("name") or ""),
                "imei": _extract_digits(d.get("imei") or ""),
                "device_mobile": _extract_digits(active.get("msisdn") or ""),
            }
            for col, val in candidatos.items():
                if _vacio(row.get(col)) and not _vacio(val):
                    cambios[col] = val
            cs = _simpro_status_ident(active.get("customer_status"))
            ws = _simpro_status_ident(active.get("workflow_status"))
            if cs:
                cambios["sim_customer_status"] = cs
                cambios["sim_state"] = ws or cs

        imei_ref = cambios.get("imei") or row.get("imei") or ""
        if imei_ref and _vacio(row.get("plataforma")):
            cursor.execute(
                "SELECT plataforma, usuario, nombre_cliente "
                "FROM reportes_servicio WHERE imei=%s LIMIT 1",
                (imei_ref,),
            )
            rep = cursor.fetchone()
            if rep:
                if rep.get("plataforma"):
                    cambios["plataforma"] = rep["plataforma"]
                if _vacio(row.get("deaccount")) and _vacio(cambios.get("deaccount")) and rep.get("usuario"):
                    cambios["deaccount"] = rep["usuario"]
                if _vacio(row.get("account_name")) and _vacio(cambios.get("account_name")) and rep.get("nombre_cliente"):
                    cambios["account_name"] = rep["nombre_cliente"]

        if not cambios:
            continue
        sets = ", ".join(f"{k}=%s" for k in cambios) + ", verificado_en=NOW()"
        upd.execute(
            f"UPDATE consultas_sim SET {sets} WHERE id=%s",
            (*cambios.values(), row["id"]),
        )
        actualizados += 1

    db.commit()
    upd.close()

    cursor.execute(f"SELECT COUNT(*) AS n FROM consultas_sim WHERE {_CONSULTA_SIM_INCOMPLETO_SQL}")
    restantes = cursor.fetchone()["n"]
    cursor.close(); db.close()
    return {"procesados": len(pendientes), "actualizados": actualizados, "restantes": restantes}


@app.post("/api/utilidades/consultas-sim/refrescar-simpro")
def refrescar_simpro_consultas_sim(data: dict = Body(default={})):
    """Da de alta los SIM de SIMPRO que faltan en la tabla (match por ICCID) y
    rellena `activation_date` / `vigencia_sim` en los que ya existen pero los
    tienen vacíos (los metió una versión vieja sin esos datos). Sólo rellena
    huecos: nunca pisa un valor ya escrito a mano. Re-ejecutable."""
    db = _get_db()
    cursor = db.cursor(dictionary=True)

    # 1) Lo que ya tenemos, con activation_date / vigencia para detectar huecos.
    cursor.execute(
        "SELECT iccid, activation_date, vigencia_sim FROM consultas_sim WHERE iccid <> ''"
    )
    existentes = {r["iccid"]: r for r in cursor.fetchall()}

    def _vacio(v):
        return not str(v or "").strip()

    # 2) Recorre SIMPRO: separa los que faltan de los que están incompletos.
    faltantes, incompletos = {}, {}
    revisados = 0
    for s in _simpro_iter_sims():
        revisados += 1
        ic = str(s.get("iccid") or "")
        if not ic:
            continue
        row = existentes.get(ic)
        if row is None:
            faltantes[ic] = s
        elif _vacio(row["activation_date"]) or _vacio(row["vigencia_sim"]):
            incompletos[ic] = s

    objetivo = list(faltantes) + list(incompletos)
    if not objetivo:
        cursor.close(); db.close()
        return {"nuevos": 0, "actualizados": 0, "ya_existian": len(existentes),
                "revisados_simpro": revisados}

    # 3) details en lotes: fecha, vigencia, MSISDN, status.
    det = {}
    for i in range(0, len(objetivo), 30):
        try:
            resp = _simpro_get("/api/v3/sims/details", {"identifiers": ",".join(objetivo[i:i + 30])})
            for d in (resp if isinstance(resp, list) else []):
                ic = str(d.get("iccid") or "")
                if ic:
                    det[ic] = _simpro_detail_parse(d)
        except HTTPException:
            pass

    w = db.cursor()
    nuevos = 0
    for ic, s in faltantes.items():
        p = det.get(ic) or {}
        msisdn = _extract_digits(s.get("msisdn") or "") or p.get("msisdn") or ""
        w.execute(
            """INSERT INTO consultas_sim
               (tipo, activation_date, deaccount, account_name, plataforma,
                imei, iccid, device_mobile, vigencia_sim, sim_customer_status)
               VALUES ('activacion',%s,'','','','',%s,%s,%s,%s)""",
            (p.get("activation_date") or "", ic, msisdn,
             p.get("contract_end_date") or "",
             p.get("customer_status") or _simpro_status_ident(s.get("status"))),
        )
        nuevos += 1

    actualizados = 0
    for ic in incompletos:
        p = det.get(ic) or {}
        row = existentes[ic]
        cambios = {}
        if _vacio(row["activation_date"]) and (p.get("activation_date") or ""):
            cambios["activation_date"] = p["activation_date"]
        if _vacio(row["vigencia_sim"]) and (p.get("contract_end_date") or ""):
            cambios["vigencia_sim"] = p["contract_end_date"]
        if not cambios:
            continue
        sets = ", ".join(f"{k}=%s" for k in cambios)
        w.execute(f"UPDATE consultas_sim SET {sets} WHERE iccid=%s", (*cambios.values(), ic))
        actualizados += 1

    db.commit()
    w.close()
    cursor.close(); db.close()
    return {"nuevos": nuevos, "actualizados": actualizados,
            "ya_existian": len(existentes), "revisados_simpro": revisados}


def _get_consulta_sim_or_404(cursor, record_id: int) -> dict:
    cursor.execute("SELECT * FROM consultas_sim WHERE id=%s", (record_id,))
    row = cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Registro no encontrado")
    return row


# Estado SIMPRO que se considera "SIM dado de baja".
_SIMPRO_STATES_BAJA = {"ceased", "cancelled", "canceled", "terminated", "stopped"}


@app.post("/api/utilidades/consultas-sim/{record_id}/verificar-estado")
def verificar_estado_consulta_sim(record_id: int):
    """Consulta SIMPRO (details + usage) y refresca estado contractual,
    conectividad real y salud derivada. No cambia el `tipo`."""
    db = _get_db()
    cursor = db.cursor(dictionary=True)
    row = _get_consulta_sim_or_404(cursor, record_id)
    identifier = _consulta_sim_identifier(row)
    if not identifier:
        cursor.close(); db.close()
        raise HTTPException(status_code=400, detail="El registro no tiene ICCID ni SIM ESPAÑOL para consultar")

    first = _simpro_one_detail(identifier)
    p = _simpro_detail_parse(first)
    customer_status = p["customer_status"]
    vigencia = p["contract_end_date"] or row.get("vigencia_sim") or ""
    activacion = p["activation_date"] or row.get("activation_date") or ""
    iccid = p["iccid"] or row.get("iccid") or ""
    msisdn = p["msisdn"] or str(row.get("device_mobile") or "")

    # Conectividad real (sims/usage) — la que dice si el SIM realmente vive.
    u = _usage_de_simpro(iccid)
    last_seen = u["last_seen"] or p["last_seen"] or ""
    in_session = u["in_session"] if u["in_session"] is not None else p["in_current_session"]

    cols = {
        "sim_customer_status": customer_status,
        "vigencia_sim": vigencia,
        "activation_date": activacion,
        "iccid": iccid,
        "device_mobile": msisdn,
    }
    if p["network_imei"]:
        cols["network_imei"] = p["network_imei"]
    if last_seen:
        cols["last_seen"] = last_seen
    if in_session is not None:
        cols["in_session"] = 1 if in_session else 0
    if u["data_usage_mb"] is not None:
        cols["data_usage_mb"] = u["data_usage_mb"]
        cols["sin_trafico"] = u["sin_trafico"]
        cols["usage_verificado_en"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cols["imei_lock"] = 1 if p["imei_lock"] else 0
    cols["imei_lock_imei"] = p["imei_lock_imei"] or None
    if p["bar_full"] is not None:
        cols["bar_full"] = 1 if p["bar_full"] else 0
    nuevo_estado = _derivar_sim_state(p, row.get("sim_state"))
    if nuevo_estado is not None:
        cols["sim_state"] = nuevo_estado
        if nuevo_estado != "suspendido_temporal":
            cols["suspendido_desde"] = None

    cols["salud"] = _derivar_salud(
        customer_status, cols.get("sim_state") or row.get("sim_state"),
        last_seen, in_session,
        u["sin_trafico"] if u["sin_trafico"] is not None else row.get("sin_trafico"),
    )

    sets = ", ".join(f"{k}=%s" for k in cols) + ", verificado_en=NOW()"
    upd = db.cursor()
    upd.execute(f"UPDATE consultas_sim SET {sets} WHERE id=%s", (*cols.values(), record_id))
    db.commit()
    upd.close()
    row = _get_consulta_sim_or_404(cursor, record_id)
    cursor.close(); db.close()
    es_baja = customer_status.strip().lower() in _SIMPRO_STATES_BAJA
    return {"item": _serialize_consulta_sim(row), "es_baja_en_simpro": es_baja, "salud": cols["salud"]}


@app.post("/api/utilidades/consultas-sim/{record_id}/suspender")
def suspender_consulta_sim(record_id: int, data: dict = Body(default={})):
    """Corta la señal: barra total de tráfico (full_bar) vía SIMPRO
    `POST /api/v3/sims/bars` (required_state=true). Es ASÍNCRONO: SIMPRO
    devuelve un request_number y aplica la barra en unos minutos."""
    db = _get_db()
    cursor = db.cursor(dictionary=True)
    row = _get_consulta_sim_or_404(cursor, record_id)
    identifier = _consulta_sim_identifier(row)
    if not identifier:
        cursor.close(); db.close()
        raise HTTPException(status_code=400, detail="El registro no tiene ICCID ni SIM ESPAÑOL")

    res = _simpro_write("POST", "/api/v3/sims/bars", {
        "identifiers": [identifier], "bar_name": "full_bar", "required_state": True,
    })
    req = _simpro_request_number(res)

    upd = db.cursor()
    upd.execute(
        "UPDATE consultas_sim SET sim_state='suspendido_temporal', bar_full=1, suspendido_desde=NOW() WHERE id=%s",
        (record_id,),
    )
    db.commit()
    upd.close()

    _evento_sim(record_id, "suspender", {"identifier": identifier},
                {"request_number": req}, ok=True)
    row = _get_consulta_sim_or_404(cursor, record_id)
    cursor.close(); db.close()
    return {
        "item": _serialize_consulta_sim(row),
        "request_number": req,
        "mensaje": (f"Corte de señal solicitado a SIMPRO (request {req}). "
                    "Es asíncrono: se aplica en unos minutos. Confirma con 'Verificar estado'."),
    }


@app.post("/api/utilidades/consultas-sim/{record_id}/reactivar")
def reactivar_consulta_sim(record_id: int):
    """Restablece la señal: quita la barra total vía SIMPRO
    `POST /api/v3/sims/bars` (required_state=false). También asíncrono."""
    db = _get_db()
    cursor = db.cursor(dictionary=True)
    row = _get_consulta_sim_or_404(cursor, record_id)
    identifier = _consulta_sim_identifier(row)
    if not identifier:
        cursor.close(); db.close()
        raise HTTPException(status_code=400, detail="El registro no tiene ICCID ni SIM ESPAÑOL")

    res = _simpro_write("POST", "/api/v3/sims/bars", {
        "identifiers": [identifier], "bar_name": "full_bar", "required_state": False,
    })
    req = _simpro_request_number(res)

    upd = db.cursor()
    upd.execute(
        "UPDATE consultas_sim SET sim_state='activo', bar_full=0, suspendido_desde=NULL WHERE id=%s",
        (record_id,),
    )
    db.commit()
    upd.close()
    _evento_sim(record_id, "reactivar", {"identifier": identifier},
                {"request_number": req}, ok=True)
    row = _get_consulta_sim_or_404(cursor, record_id)
    cursor.close(); db.close()
    return {
        "item": _serialize_consulta_sim(row),
        "request_number": req,
        "mensaje": (f"Restablecimiento de señal solicitado a SIMPRO (request {req}). "
                    "Es asíncrono: se aplica en unos minutos. Confirma con 'Verificar estado'."),
    }


@app.post("/api/utilidades/consultas-sim/{record_id}/cancelar")
def cancelar_consulta_sim(record_id: int, data: dict = Body(default={})):
    """Cancelación definitiva en SIMPRO. `cancellation_date` opcional
    (dd/mm/YYYY); por defecto hoy. Marca el registro como `cancelado`."""
    db = _get_db()
    cursor = db.cursor(dictionary=True)
    row = _get_consulta_sim_or_404(cursor, record_id)
    identifier = _consulta_sim_identifier(row)
    if not identifier:
        cursor.close(); db.close()
        raise HTTPException(status_code=400, detail="El registro no tiene ICCID ni SIM ESPAÑOL")

    fecha = str(data.get("cancellation_date") or "").strip() or datetime.now().strftime("%d/%m/%Y")
    _simpro_write("POST", "/api/v3/sims/cancel", {
        "items": [{"identifier": identifier, "cancellation_date": fecha, "enable_full_bar": True}],
    })

    upd = db.cursor()
    upd.execute(
        "UPDATE consultas_sim SET tipo='cancelado', sim_state='cancelacion_programada' WHERE id=%s",
        (record_id,),
    )
    db.commit()
    upd.close()
    row = _get_consulta_sim_or_404(cursor, record_id)
    cursor.close(); db.close()
    _evento_sim(record_id, "cancelar", {"cancellation_date": fecha}, "",
                usuario=str(data.get("usuario") or "").strip() or None)
    return {"item": _serialize_consulta_sim(row), "cancellation_date": fecha}


@app.post("/api/utilidades/consultas-sim/{record_id}/detener-cancelacion")
def detener_cancelacion_consulta_sim(record_id: int):
    db = _get_db()
    cursor = db.cursor(dictionary=True)
    row = _get_consulta_sim_or_404(cursor, record_id)
    identifier = _consulta_sim_identifier(row)
    if not identifier:
        cursor.close(); db.close()
        raise HTTPException(status_code=400, detail="El registro no tiene ICCID ni SIM ESPAÑOL")

    _simpro_write("POST", "/api/v3/sims/stop-cancellation", {"identifier": identifier})

    upd = db.cursor()
    upd.execute("UPDATE consultas_sim SET sim_state='activo' WHERE id=%s", (record_id,))
    db.commit()
    upd.close()
    row = _get_consulta_sim_or_404(cursor, record_id)
    cursor.close(); db.close()
    _evento_sim(record_id, "detener-cancelacion", "", "")
    return {"item": _serialize_consulta_sim(row)}


@app.post("/api/utilidades/consultas-sim/{record_id}/verificar-consumo")
def verificar_consumo_consulta_sim(record_id: int):
    """Consulta SIMPRO sims/usage y guarda el consumo del mes (MB) + bandera
    'sin tráfico' (sin sesión activa y sin bytes en el mes)."""
    db = _get_db()
    cursor = db.cursor(dictionary=True)
    row = _get_consulta_sim_or_404(cursor, record_id)
    iccid = str(row.get("iccid") or "").strip()
    if not iccid:
        cursor.close(); db.close()
        raise HTTPException(status_code=400, detail="El registro no tiene ICCID para consultar consumo")

    u = _usage_de_simpro(iccid)
    salud = _derivar_salud(row.get("sim_customer_status"), row.get("sim_state"),
                           u["last_seen"] or row.get("last_seen"), u["in_session"], u["sin_trafico"])

    upd = db.cursor()
    upd.execute(
        "UPDATE consultas_sim SET data_usage_mb=%s, sin_trafico=%s, last_seen=COALESCE(NULLIF(%s,''), last_seen), "
        "in_session=%s, salud=%s, usage_verificado_en=NOW() WHERE id=%s",
        (u["data_usage_mb"], u["sin_trafico"], u["last_seen"],
         (1 if u["in_session"] else 0) if u["in_session"] is not None else None, salud, record_id),
    )
    db.commit()
    upd.close()
    row = _get_consulta_sim_or_404(cursor, record_id)
    cursor.close(); db.close()
    return {"item": _serialize_consulta_sim(row), "last_seen": u["last_seen"],
            "in_current_session": u["in_session"], "salud": salud}


@app.post("/api/utilidades/consultas-sim/{record_id}/sync-simpro")
def sync_consulta_sim_a_simpro(record_id: int):
    """Empuja a SIMPRO el 'usuario' del registro como custom_field1 (el campo
    documentado como username). Otros custom fields quedan pendientes de
    definir el mapeo con el cliente."""
    db = _get_db()
    cursor = db.cursor(dictionary=True)
    row = _get_consulta_sim_or_404(cursor, record_id)
    identifier = _consulta_sim_identifier(row)
    usuario = str(row.get("deaccount") or "").strip()
    if not identifier:
        cursor.close(); db.close()
        raise HTTPException(status_code=400, detail="El registro no tiene ICCID ni SIM ESPAÑOL")
    if not usuario:
        cursor.close(); db.close()
        raise HTTPException(status_code=400, detail="El registro no tiene 'usuario' para enviar")

    _simpro_write("PATCH", "/api/v3/sims/custom-fields", {
        "identifiers": [identifier], "custom_field1": usuario,
    })
    cursor.close(); db.close()
    return {"message": "Enviado a SIMPRO", "custom_field1": usuario}


def _serialize_consulta_sim(row: dict) -> dict:
    for key in ("creado_en", "verificado_en", "suspendido_desde", "usage_verificado_en"):
        if row.get(key) and hasattr(row[key], "isoformat"):
            row[key] = row[key].isoformat()
    if row.get("data_usage_mb") is not None:
        row["data_usage_mb"] = float(row["data_usage_mb"])
    if not row.get("salud"):
        row["salud"] = _derivar_salud(
            row.get("sim_customer_status"), row.get("sim_state"),
            row.get("last_seen"), row.get("in_session"), row.get("sin_trafico"),
        )
    return row


# ══════════ SIMPRO administración: bloqueo por equipo, refresh, cambio de
# plan, cotización de cancelación, historial de consumo, swap de tarjeta,
# reasignación a otro equipo, activación, catálogos, alertas y facturas. Todo
# son wrappers finos sobre la API v3 (_simpro_write / _simpro_get). ══════════

@app.get("/api/utilidades/consultas-sim/{record_id}")
def get_consulta_sim(record_id: int):
    db = _get_db()
    cursor = db.cursor(dictionary=True)
    row = _get_consulta_sim_or_404(cursor, record_id)
    cursor.close(); db.close()
    return _serialize_consulta_sim(row)


@app.post("/api/utilidades/consultas-sim/{record_id}/preparar-lock")
def preparar_lock_consulta_sim(record_id: int, data: dict = Body(default={})):
    """Antes de bloquear: fuerza el re-registro del SIM en la red y espera a que
    la red reporte el IMEI del equipo OBJETIVO (evita casar al equipo anterior
    si el nuevo aún no ha reportado). Devuelve si ya coincide."""
    db = _get_db()
    cursor = db.cursor(dictionary=True)
    row = _get_consulta_sim_or_404(cursor, record_id)
    iccid = str(row.get("iccid") or "").strip()
    identifier = _consulta_sim_identifier(row)
    rec_imei = _extract_digits(row.get("imei") or "")
    cursor.close(); db.close()
    if not identifier:
        raise HTTPException(status_code=400, detail="El registro no tiene ICCID ni SIM ESPAÑOL")

    objetivo = _extract_digits(data.get("imei_objetivo") or "") or rec_imei
    intentos = max(1, min(int(data.get("intentos") or 6), 10))
    espera_s = max(3, min(int(data.get("espera_s") or 8), 15))

    try:
        _simpro_write("POST", "/api/v3/sims/refresh", {"identifiers": [identifier]})
    except HTTPException:
        pass  # el refresh puede fallar; seguimos sondeando

    hist = []
    p = {}
    for i in range(intentos):
        _time.sleep(espera_s)
        p = _simpro_detail_parse(_simpro_one_detail(iccid or identifier))
        seen = p.get("network_imei") or ""
        mins = _minutos_desde(p.get("last_seen") or "")
        hist.append({"seen": seen, "last_seen": p.get("last_seen"), "minutos": mins})
        if objetivo and seen and _imei_core(seen) == _imei_core(objetivo):
            break

    seen = p.get("network_imei") or ""
    match = bool(objetivo and seen and _imei_core(seen) == _imei_core(objetivo))
    return {
        "match": match,
        "imei_objetivo": objetivo,
        "network_imei": seen,
        "last_seen": p.get("last_seen"),
        "minutos_desde_ultima_senal": _minutos_desde(p.get("last_seen") or ""),
        "in_current_session": p.get("in_current_session"),
        "intentos": hist,
        "mensaje": ("La red ya reporta el equipo objetivo. Puedes bloquear."
                    if match else
                    "La red todavía NO reporta el equipo objetivo. Verifica que el SIM "
                    "esté en ese equipo y que esté encendido/reportando; reintenta."),
    }


@app.post("/api/utilidades/consultas-sim/{record_id}/imei-lock")
def imei_lock_consulta_sim(record_id: int, data: dict = Body(default={})):
    """Casa (o suelta) el SIM a un equipo. `activar`=true bloquea, false suelta.
    SIMPRO casa al IMEI que la red ve en el SIM en ese momento — y ese dato
    puede ser del equipo ANTERIOR si el nuevo aún no reportó.

    Guardia al activar (salvo `force`): la red debe estar reportando el IMEI
    OBJETIVO (`imei_objetivo`, por defecto el del registro), comparado por el
    núcleo de 14 díg. Tras bloquear se relee y, si SIMPRO casó a otro IMEI, se
    revierte."""
    activar = bool(data.get("activar", True))
    force = bool(data.get("force"))
    usuario = str(data.get("usuario") or "").strip() or None
    db = _get_db()
    cursor = db.cursor(dictionary=True)
    row = _get_consulta_sim_or_404(cursor, record_id)
    iccid = str(row.get("iccid") or "").strip()
    rec_imei = _extract_digits(row.get("imei") or "")
    cursor.close(); db.close()
    if not iccid:
        raise HTTPException(status_code=400, detail="El registro no tiene ICCID")

    objetivo = _extract_digits(data.get("imei_objetivo") or "") or rec_imei
    seen_imei = ""
    if activar and not force:
        if not objetivo:
            raise HTTPException(status_code=400, detail=(
                "Define el IMEI objetivo (o pon el IMEI en el registro) antes de bloquear."))
        p0 = _simpro_detail_parse(_simpro_one_detail(iccid))
        seen_imei = p0.get("network_imei") or ""
        mins = _minutos_desde(p0.get("last_seen") or "")
        if not seen_imei:
            raise HTTPException(status_code=409, detail=(
                "La red no reporta ningún IMEI en este SIM. Usa 'Preparar' para forzar el "
                "re-registro desde el equipo objetivo, o repite con 'force'."))
        if _imei_core(seen_imei) != _imei_core(objetivo):
            desde = f" (última señal hace {int(mins)} min)" if mins is not None else ""
            raise HTTPException(status_code=409, detail=(
                f"La red ve el equipo {seen_imei}{desde}, NO el objetivo {objetivo}. "
                f"Si acabas de cambiar el SIM, el equipo nuevo todavía no reporta: usa "
                f"'Preparar' y espera a que coincida. Si el objetivo está mal, corrígelo. "
                f"O repite con 'force'."))
        if mins is not None and mins > 60:
            raise HTTPException(status_code=409, detail=(
                f"La red vio el equipo objetivo pero hace {int(mins)} min; podría ser una "
                f"lectura vieja de antes del cambio. Usa 'Preparar' para forzar una señal "
                f"fresca, o repite con 'force'."))

    path = "/api/v3/sims/enable-imei-lock" if activar else "/api/v3/sims/disable-imei-lock"
    body = {"iccids": [iccid]}
    if activar and objetivo:
        body["imei"] = objetivo  # por si SIMPRO acepta IMEI explícito (si no, lo ignora)
    try:
        res = _simpro_write("POST", path, body)
    except HTTPException as e:
        _evento_sim(record_id, "imei-lock",
                    {"activar": activar, "force": force, "objetivo": objetivo, "seen_imei": seen_imei},
                    str(e.detail), ok=False, usuario=usuario)
        raise

    # Releer estado real. Si SIMPRO casó a un IMEI distinto del objetivo, revertir.
    p1 = _simpro_detail_parse(_simpro_one_detail(iccid))
    revertido = False
    if activar and not force and objetivo and p1.get("imei_lock_imei"):
        if _imei_core(p1["imei_lock_imei"]) != _imei_core(objetivo):
            try:
                _simpro_write("POST", "/api/v3/sims/disable-imei-lock", {"iccids": [iccid]})
                revertido = True
            except HTTPException:
                pass
            _evento_sim(record_id, "imei-lock",
                        {"activar": True, "objetivo": objetivo},
                        {"caso_a": p1["imei_lock_imei"], "revertido": revertido}, ok=False, usuario=usuario)
            raise HTTPException(status_code=409, detail=(
                f"SIMPRO casó el SIM al equipo {p1['imei_lock_imei']} en vez del objetivo "
                f"{objetivo}." + (" Se revirtió el bloqueo." if revertido else
                " NO se pudo revertir — quita el bloqueo a mano.")))

    db = _get_db()
    upd = db.cursor()
    lock_flag = 1 if p1["imei_lock"] else 0 if p1["imei_lock"] is not None else (1 if activar else 0)
    lock_imei = (p1["imei_lock_imei"] or objetivo or rec_imei or seen_imei or p1["network_imei"] or None) if lock_flag else None
    upd.execute(
        "UPDATE consultas_sim SET imei_lock=%s, imei_lock_imei=%s, network_imei=COALESCE(NULLIF(%s,''), network_imei), verificado_en=NOW() WHERE id=%s",
        (lock_flag, lock_imei, p1["network_imei"], record_id),
    )
    db.commit(); upd.close()
    row = _get_consulta_sim_or_404(db.cursor(dictionary=True), record_id)
    db.close()
    _evento_sim(record_id, "imei-lock",
                {"activar": activar, "force": force, "objetivo": objetivo, "seen_imei": seen_imei},
                {"imei_lock": lock_flag, "imei_lock_imei": lock_imei, "respuesta": res},
                usuario=usuario)
    req = _simpro_request_number(res)
    aviso = f" SIMPRO lo procesa en segundo plano (request {req}); confirma con 'Verificar estado' en unos minutos." if req is not None else (
        "" if p1["imei_lock"] is not None else
        " SIMPRO no reporta el estado del bloqueo; se guardó el valor solicitado. Verifica en el portal.")
    return {
        "message": ("Bloqueo por equipo activado." if activar else "Bloqueo por equipo quitado.") + aviso,
        "request_number": req,
        "item": _serialize_consulta_sim(row),
        "imei_lock": bool(lock_flag),
        "imei_lock_imei": lock_imei,
        "seen_imei": seen_imei or p1["network_imei"],
    }


@app.post("/api/utilidades/consultas-sim/{record_id}/recasar")
def recasar_consulta_sim(record_id: int, data: dict = Body(default={})):
    """Desbloquea el SIM tras `locked_due_to_imei_change`. `disable-imei-lock`
    de SIMPRO es la única ruta y es ASÍNCRONA (devuelve request_number; el
    estado se limpia minutos después). Encola la petición y sondea un rato;
    si no alcanza a limpiarse devuelve `desbloqueado:false` + el request_number
    para revisar luego con 'Verificar estado'. NO re-arma el lock ni cambia el
    `imei` del registro."""
    usuario = str(data.get("usuario") or "").strip() or None
    db = _get_db()
    cursor = db.cursor(dictionary=True)
    row = _get_consulta_sim_or_404(cursor, record_id)
    iccid = str(row.get("iccid") or "").strip()
    cursor.close(); db.close()
    if not iccid:
        raise HTTPException(status_code=400, detail="El registro no tiene ICCID")

    try:
        res = _simpro_write("POST", "/api/v3/sims/disable-imei-lock", {"iccids": [iccid]})
    except HTTPException as e:
        _evento_sim(record_id, "desbloquear-imei", {"iccid": iccid}, str(e.detail), ok=False, usuario=usuario)
        raise
    request_number = _simpro_request_number(res)

    # Sondear hasta ~72s por si SIMPRO lo procesa rápido.
    p1 = {}
    for _ in range(9):
        _time.sleep(8)
        p1 = _simpro_detail_parse(_simpro_one_detail(iccid))
        if p1.get("customer_status", "").strip().lower() != "locked_due_to_imei_change":
            break
    desbloqueado = p1.get("customer_status", "").strip().lower() != "locked_due_to_imei_change"

    db = _get_db()
    upd = db.cursor()
    nuevo_estado = _derivar_sim_state(p1, row.get("sim_state"))
    upd.execute(
        "UPDATE consultas_sim SET imei_lock=%s, imei_lock_imei=%s, network_imei=COALESCE(NULLIF(%s,''), network_imei), "
        "sim_customer_status=%s, sim_state=COALESCE(%s, sim_state), verificado_en=NOW() WHERE id=%s",
        (0 if desbloqueado else 1, None if desbloqueado else row.get("imei_lock_imei"),
         p1.get("network_imei") or "", p1.get("customer_status"), nuevo_estado, record_id),
    )
    db.commit(); upd.close()
    out = _get_consulta_sim_or_404(db.cursor(dictionary=True), record_id)
    db.close()

    _evento_sim(record_id, "desbloquear-imei", {"iccid": iccid},
                {"request_number": request_number, "estado_final": p1.get("customer_status"),
                 "desbloqueado": desbloqueado}, ok=True, usuario=usuario)
    return {
        "item": _serialize_consulta_sim(out),
        "desbloqueado": desbloqueado,
        "estado_final": p1.get("customer_status"),
        "request_number": request_number,
        "message": ("SIM desbloqueado." if desbloqueado else
                    f"Desbloqueo ENCOLADO en SIMPRO (request {request_number}). Es asíncrono: "
                    f"espera unos minutos y pulsa 'Verificar estado'. Cuando figure 'active', "
                    f"usa 'Preparar' + 'Bloquear' para re-casar al equipo correcto."),
    }


@app.post("/api/utilidades/consultas-sim/{record_id}/refrescar-red")
def refrescar_red_consulta_sim(record_id: int):
    """Fuerza el re-registro del SIM en la red (cuando no conecta)."""
    db = _get_db()
    cursor = db.cursor(dictionary=True)
    row = _get_consulta_sim_or_404(cursor, record_id)
    identifier = _consulta_sim_identifier(row)
    cursor.close(); db.close()
    if not identifier:
        raise HTTPException(status_code=400, detail="El registro no tiene ICCID ni SIM ESPAÑOL")
    res = _simpro_write("POST", "/api/v3/sims/refresh", {"identifiers": [identifier]})
    return {"message": "Refresh enviado a SIMPRO", "respuesta": res}


@app.post("/api/utilidades/consultas-sim/{record_id}/cambiar-solucion")
def cambiar_solucion_consulta_sim(record_id: int, data: dict = Body(...)):
    """Cambia el SIM a otra Customer Solution (otro plan/periodo)."""
    solucion = str(data.get("customer_solution") or "").strip()
    if not solucion:
        raise HTTPException(status_code=400, detail="Falta 'customer_solution'")
    db = _get_db()
    cursor = db.cursor(dictionary=True)
    row = _get_consulta_sim_or_404(cursor, record_id)
    identifier = _consulta_sim_identifier(row)
    cursor.close(); db.close()
    if not identifier:
        raise HTTPException(status_code=400, detail="El registro no tiene ICCID ni SIM ESPAÑOL")
    res = _simpro_write("POST", "/api/v3/sims/change-customer-solution", {
        "identifiers": [identifier], "customer_solution": solucion,
    })
    return {"message": "Plan cambiado", "respuesta": res}


@app.post("/api/utilidades/consultas-sim/{record_id}/cotizar-cancelacion")
def cotizar_cancelacion_consulta_sim(record_id: int, data: dict = Body(default={})):
    """Pide a SIMPRO cuánto costaría cancelar el SIM (sin cancelarlo)."""
    db = _get_db()
    cursor = db.cursor(dictionary=True)
    row = _get_consulta_sim_or_404(cursor, record_id)
    identifier = _consulta_sim_identifier(row)
    cursor.close(); db.close()
    if not identifier:
        raise HTTPException(status_code=400, detail="El registro no tiene ICCID ni SIM ESPAÑOL")
    fecha = str(data.get("cancellation_date") or "").strip() or datetime.now().strftime("%d/%m/%Y")
    res = _simpro_write("POST", "/api/v3/sims/cancellation-quote", {
        "items": [{"identifier": identifier, "cancellation_date": fecha, "enable_full_bar": True}],
    })
    return {"cotizacion": res, "cancellation_date": fecha}


@app.get("/api/utilidades/consultas-sim/{record_id}/historial-consumo")
def historial_consumo_consulta_sim(record_id: int, meses: int = Query(3, ge=1, le=12)):
    """Consumo mes a mes del SIM (últimos `meses` meses)."""
    db = _get_db()
    cursor = db.cursor(dictionary=True)
    row = _get_consulta_sim_or_404(cursor, record_id)
    iccid = str(row.get("iccid") or "").strip()
    cursor.close(); db.close()
    if not iccid:
        raise HTTPException(status_code=400, detail="El registro no tiene ICCID")
    hoy = datetime.now()
    salida = []
    for i in range(1, meses + 1):
        y, m = hoy.year, hoy.month - i
        while m <= 0:
            m += 12
            y -= 1
        etiqueta = f"{y:04d}-{m:02d}"
        try:
            res = _simpro_get("/api/v3/sims/usage-history", {"month": m, "identifiers": iccid})
            salida.append({"mes": etiqueta, "datos": res})
        except HTTPException as e:
            salida.append({"mes": etiqueta, "error": e.detail})
    return {"iccid": iccid, "historial": salida}


@app.post("/api/utilidades/consultas-sim/{record_id}/swap-iccid")
def swap_iccid_consulta_sim(record_id: int, data: dict = Body(...)):
    """Cambia la tarjeta física conservando número, plan y vigencia. El
    registro local queda apuntando al ICCID nuevo."""
    nuevo_iccid = str(data.get("new_iccid") or "").strip()
    if not nuevo_iccid:
        raise HTTPException(status_code=400, detail="Falta 'new_iccid'")
    db = _get_db()
    cursor = db.cursor(dictionary=True)
    row = _get_consulta_sim_or_404(cursor, record_id)
    iccid = str(row.get("iccid") or "").strip()
    if not iccid:
        cursor.close(); db.close()
        raise HTTPException(status_code=400, detail="El registro no tiene ICCID de origen")
    era_bloqueado = bool(row.get("imei_lock"))
    _simpro_write("POST", "/api/v3/sims/iccid-swap", [{"iccid": iccid, "new_iccid": nuevo_iccid}])
    upd = db.cursor()
    # El bloqueo por equipo vivía sobre el ICCID viejo: en la tarjeta nueva
    # queda como desconocido hasta re-verificar.
    upd.execute(
        "UPDATE consultas_sim SET iccid=%s, imei_lock=0, imei_lock_imei=NULL, verificado_en=NOW() WHERE id=%s",
        (nuevo_iccid, record_id),
    )
    db.commit(); upd.close()
    row = _get_consulta_sim_or_404(cursor, record_id)
    cursor.close(); db.close()
    avisos = []
    if era_bloqueado:
        avisos.append("La tarjeta anterior tenía bloqueo por equipo. Verifica el bloqueo "
                      "en la tarjeta nueva desde Acciones SIMPRO (botón 'Verificar estado').")
    _evento_sim(record_id, "swap-iccid",
                {"iccid_viejo": iccid, "iccid_nuevo": nuevo_iccid, "era_bloqueado": era_bloqueado},
                {"avisos": avisos}, usuario=str(data.get("usuario") or "").strip() or None)
    return {"item": _serialize_consulta_sim(row), "avisos": avisos}


@app.get("/api/utilidades/consultas-sim/{record_id}/eventos")
def eventos_consulta_sim(record_id: int, limit: int = Query(50, ge=1, le=200)):
    """Bitácora de acciones SIMPRO sobre el registro (más recientes primero)."""
    db = _get_db()
    cursor = db.cursor(dictionary=True)
    cursor.execute(
        "SELECT id, accion, detalle, resultado, ok, usuario, creado_en "
        "FROM consultas_sim_eventos WHERE consulta_sim_id=%s ORDER BY id DESC LIMIT %s",
        (record_id, limit),
    )
    rows = cursor.fetchall()
    cursor.close(); db.close()
    for r in rows:
        if r.get("creado_en") and hasattr(r["creado_en"], "isoformat"):
            r["creado_en"] = r["creado_en"].isoformat()
    return {"eventos": rows}


@app.get("/api/utilidades/consultas-sim/{record_id}/simpro-raw")
def simpro_raw_consulta_sim(record_id: int):
    """Devuelve el JSON crudo de `sims/details` para este registro. Para
    inspeccionar qué campos expone SIMPRO (bloqueo por equipo, barras, etc.)."""
    db = _get_db()
    cursor = db.cursor(dictionary=True)
    row = _get_consulta_sim_or_404(cursor, record_id)
    identifier = _consulta_sim_identifier(row)
    cursor.close(); db.close()
    if not identifier:
        raise HTTPException(status_code=400, detail="El registro no tiene ICCID ni SIM ESPAÑOL")
    detalle = _simpro_one_detail(identifier)
    return {"identifier": identifier, "parsed": _simpro_detail_parse(detalle), "raw": detalle}


@app.get("/api/utilidades/simpro/customer-solutions")
def simpro_customer_solutions(billing_account: str = Query(None)):
    params = {"billing-account": billing_account} if billing_account else {}
    return _simpro_get("/api/v3/customer-solutions", params)


@app.get("/api/utilidades/simpro/billing-accounts")
def simpro_billing_accounts():
    return _simpro_get("/api/v3/billing-accounts", {})


@app.get("/api/utilidades/simpro/tariffs")
def simpro_tariffs(account_numbers: str = Query(None)):
    params = {"account_numbers": account_numbers} if account_numbers else {}
    return _simpro_get("/api/v3/tariffs", params)


@app.post("/api/utilidades/simpro/activar-sims")
def simpro_activar_sims(data: dict = Body(...)):
    """Activa uno o varios SIM nuevos con un plan. Si se manda
    `billing_account_number` se usa activation-assignment."""
    iccids = [str(x).strip() for x in (data.get("iccids") or []) if str(x).strip()]
    solucion = str(data.get("customer_solution") or "").strip()
    cuenta = str(data.get("billing_account_number") or "").strip()
    if not iccids or not solucion:
        raise HTTPException(status_code=400, detail="Se requieren 'iccids' y 'customer_solution'")
    if cuenta:
        res = _simpro_write("POST", "/api/v3/activation-assignment", {
            "iccids": iccids, "customer_solution": solucion, "billing_account_number": cuenta,
        })
    else:
        res = _simpro_write("POST", "/api/v3/sims/activation", {
            "iccids": iccids, "customer_solution": solucion,
        })
    return {"message": "Activación solicitada", "respuesta": res}


@app.get("/api/utilidades/simpro/alertas-consumo")
def simpro_alertas_consumo():
    return _simpro_get("/api/v3/usage/daily-alerts", {})


@app.get("/api/utilidades/simpro/facturas")
def simpro_facturas(billing_account: str = Query(None)):
    params = {"billing-account": billing_account} if billing_account else {}
    return _simpro_get("/api/v3/invoices", params)


@app.delete("/api/utilidades/consultas-sim/{record_id}")
def delete_consulta_sim(record_id: int):
    db = _get_db()
    cursor = db.cursor()
    cursor.execute("DELETE FROM consultas_sim WHERE id=%s", (record_id,))
    db.commit()
    changed = cursor.rowcount
    cursor.close()
    db.close()
    if changed == 0:
        raise HTTPException(status_code=404, detail="Registro no encontrado")
    return {"id": record_id, "message": "Eliminado"}


# ═══════════════════════════════════════════════════════════════════════
# ══════════════ CASOS DE WHATSAPP (seguimiento del bot) ══════════════
# ═══════════════════════════════════════════════════════════════════════

CATEGORIAS_CASO = ('tramite', 'soporte_equipo_app', 'soporte_dudas', 'soporte_accesos', 'otro')
ESTADOS_CASO = ('abierto', 'en_progreso', 'esperando_cliente', 'escalado', 'resuelto', 'cerrado')


@app.on_event("startup")
def crear_tablas_whatsapp_casos():
    db = _get_db()
    cursor = db.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS whatsapp_casos (
            id INT AUTO_INCREMENT PRIMARY KEY,
            telefono VARCHAR(20) NOT NULL,
            nombre_contacto VARCHAR(255) NULL,
            categoria VARCHAR(30) NOT NULL DEFAULT 'otro',
            estado VARCHAR(30) NOT NULL DEFAULT 'abierto',
            resumen VARCHAR(500) NULL,
            diagnostico TEXT NULL,
            flow_id VARCHAR(100) NULL,
            referencia_tipo VARCHAR(20) NULL,
            referencia_id INT NULL,
            atendido_por VARCHAR(100) NULL,
            conversation_id VARCHAR(100) NULL,
            account_id VARCHAR(100) NULL,
            intervencion_humana TINYINT(1) NOT NULL DEFAULT 0,
            plataforma VARCHAR(20) NULL,
            imei VARCHAR(20) NULL,
            sim VARCHAR(20) NULL,
            cuenta_plataforma VARCHAR(100) NULL,
            creado_fecha DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            ultima_actividad DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS whatsapp_mensajes (
            id INT AUTO_INCREMENT PRIMARY KEY,
            caso_id INT NOT NULL,
            direccion VARCHAR(10) NOT NULL,
            autor VARCHAR(10) NOT NULL DEFAULT 'bot',
            texto TEXT NULL,
            media_url VARCHAR(500) NULL,
            fecha DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (caso_id) REFERENCES whatsapp_casos(id) ON DELETE CASCADE
        )
    """)
    # Migraciones para instalaciones que ya tenían estas tablas sin estas columnas
    for _col_sql in (
        "ALTER TABLE whatsapp_casos ADD COLUMN diagnostico TEXT NULL",
        "ALTER TABLE whatsapp_casos ADD COLUMN conversation_id VARCHAR(100) NULL",
        "ALTER TABLE whatsapp_casos ADD COLUMN account_id VARCHAR(100) NULL",
        "ALTER TABLE whatsapp_casos ADD COLUMN intervencion_humana TINYINT(1) NOT NULL DEFAULT 0",
        "ALTER TABLE whatsapp_casos ADD COLUMN plataforma VARCHAR(20) NULL",
        "ALTER TABLE whatsapp_casos ADD COLUMN imei VARCHAR(20) NULL",
        "ALTER TABLE whatsapp_casos ADD COLUMN sim VARCHAR(20) NULL",
        "ALTER TABLE whatsapp_casos ADD COLUMN cuenta_plataforma VARCHAR(100) NULL",
        "ALTER TABLE whatsapp_mensajes ADD COLUMN media_url VARCHAR(500) NULL",
        "ALTER TABLE whatsapp_mensajes ADD COLUMN autor VARCHAR(10) NOT NULL DEFAULT 'bot'",
    ):
        try:
            cursor.execute(_col_sql)
        except Exception:
            pass
    db.commit()
    cursor.close()
    db.close()


class WhatsappMensajeIn(BaseModel):
    telefono: str
    nombre_contacto: Optional[str] = None
    direccion: str  # 'in' | 'out'
    texto: Optional[str] = None
    media_url: Optional[str] = None
    diagnostico: Optional[str] = None
    categoria: Optional[str] = None
    estado: Optional[str] = None
    flow_id: Optional[str] = None
    referencia_tipo: Optional[str] = None
    referencia_id: Optional[int] = None
    conversation_id: Optional[str] = None
    account_id: Optional[str] = None
    plataforma: Optional[str] = None
    imei: Optional[str] = None
    sim: Optional[str] = None
    cuenta_plataforma: Optional[str] = None


@app.post("/whatsapp-casos/imagen")
def subir_imagen_caso_whatsapp(archivo: UploadFile = File(...), request: Request = None):
    """El bot descarga la imagen de Zernio (requiere su propio token) y la
    resube aquí, para tener una URL pública que el panel Vue pueda mostrar
    directo en un <img>."""
    import shutil
    base_dir = os.path.join("uploads", "whatsapp_casos")
    os.makedirs(base_dir, exist_ok=True)
    filename = archivo.filename or "imagen.jpg"
    filename = ''.join(c for c in filename if c.isalnum() or c in ('-', '_', '.', ' ')).strip()
    ts = datetime.utcnow().strftime('%Y%m%d%H%M%S%f')
    dest_path = os.path.join(base_dir, f"{ts}_{filename}")
    with open(dest_path, "wb") as out:
        shutil.copyfileobj(archivo.file, out)
    rel_path = dest_path.replace("\\", "/")
    return {"url": build_public_url(rel_path, request)}


@app.post("/whatsapp-casos/mensaje")
def registrar_mensaje_whatsapp(data: WhatsappMensajeIn):
    """El bot llama esto por cada mensaje (entrante o saliente). Crea el caso
    si no hay uno abierto para ese teléfono, o actualiza el existente."""
    if data.direccion not in ('in', 'out'):
        raise HTTPException(status_code=400, detail="direccion debe ser 'in' u 'out'")
    if data.categoria and data.categoria not in CATEGORIAS_CASO:
        raise HTTPException(status_code=400, detail=f"categoria inválida. Valores: {', '.join(CATEGORIAS_CASO)}")
    if data.estado and data.estado not in ESTADOS_CASO:
        raise HTTPException(status_code=400, detail=f"estado inválido. Valores: {', '.join(ESTADOS_CASO)}")

    telefono = data.telefono.strip()
    db = _get_db()
    cursor = db.cursor(dictionary=True)
    cursor.execute(
        "SELECT id, atendido_por, intervencion_humana FROM whatsapp_casos "
        "WHERE telefono=%s AND estado NOT IN ('cerrado', 'resuelto') ORDER BY id DESC LIMIT 1",
        (telefono,)
    )
    row = cursor.fetchone()

    if row:
        caso_id = row['id']
        campos = ["ultima_actividad=NOW()"]
        valores = []
        if data.nombre_contacto:
            campos.append("nombre_contacto=%s"); valores.append(data.nombre_contacto)
        if data.categoria:
            campos.append("categoria=%s"); valores.append(data.categoria)
        if data.estado:
            campos.append("estado=%s"); valores.append(data.estado)
        if data.flow_id:
            campos.append("flow_id=%s"); valores.append(data.flow_id)
        if data.referencia_tipo:
            campos.append("referencia_tipo=%s"); valores.append(data.referencia_tipo)
        if data.referencia_id is not None:
            campos.append("referencia_id=%s"); valores.append(data.referencia_id)
        if data.texto:
            campos.append("resumen=%s"); valores.append(data.texto[:500])
        if data.diagnostico:
            campos.append("diagnostico=%s"); valores.append(data.diagnostico)
        if data.conversation_id:
            campos.append("conversation_id=%s"); valores.append(data.conversation_id)
        if data.account_id:
            campos.append("account_id=%s"); valores.append(data.account_id)
        if data.plataforma:
            campos.append("plataforma=%s"); valores.append(data.plataforma)
        if data.imei:
            campos.append("imei=%s"); valores.append(data.imei)
        if data.sim:
            campos.append("sim=%s"); valores.append(data.sim)
        if data.cuenta_plataforma:
            campos.append("cuenta_plataforma=%s"); valores.append(data.cuenta_plataforma)
        valores.append(caso_id)
        cursor2 = db.cursor()
        cursor2.execute(f"UPDATE whatsapp_casos SET {', '.join(campos)} WHERE id=%s", tuple(valores))
        cursor2.close()
    else:
        nombre_contacto_final = data.nombre_contacto
        if not nombre_contacto_final:
            # El nombre es del CONTACTO (número), no del caso — si ya se había
            # guardado a mano en un caso anterior de este mismo teléfono (aunque
            # esté cerrado/resuelto), lo heredamos en el caso nuevo.
            cursor.execute(
                "SELECT nombre_contacto FROM whatsapp_casos "
                "WHERE telefono=%s AND nombre_contacto IS NOT NULL AND nombre_contacto<>'' "
                "ORDER BY id DESC LIMIT 1",
                (telefono,)
            )
            prev = cursor.fetchone()
            if prev:
                nombre_contacto_final = prev['nombre_contacto']
        cursor2 = db.cursor()
        cursor2.execute(
            """INSERT INTO whatsapp_casos
               (telefono, nombre_contacto, categoria, estado, resumen, diagnostico, flow_id, referencia_tipo, referencia_id,
                conversation_id, account_id, plataforma, imei, sim, cuenta_plataforma)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            (telefono, nombre_contacto_final, data.categoria or 'otro', data.estado or 'abierto',
             (data.texto or '')[:500] or None, data.diagnostico, data.flow_id, data.referencia_tipo, data.referencia_id,
             data.conversation_id, data.account_id, data.plataforma, data.imei, data.sim, data.cuenta_plataforma)
        )
        caso_id = cursor2.lastrowid
        cursor2.close()
        row = {"atendido_por": None, "intervencion_humana": 0}

    if data.texto or data.media_url:
        cursor3 = db.cursor()
        cursor3.execute(
            "INSERT INTO whatsapp_mensajes (caso_id, direccion, texto, media_url) VALUES (%s, %s, %s, %s)",
            (caso_id, data.direccion, data.texto, data.media_url)
        )
        cursor3.close()

    db.commit()
    cursor.close()
    db.close()
    return {
        "caso_id": caso_id,
        "message": "Registrado",
        "atendido_por": row.get("atendido_por"),
        "intervencion_humana": bool(row.get("intervencion_humana")),
    }


def _auto_cerrar_casos_resueltos(db):
    """Archiva solos los casos 'resuelto' que llevan 48h sin actividad."""
    cursor = db.cursor()
    cursor.execute(
        "UPDATE whatsapp_casos SET estado='cerrado' "
        "WHERE estado='resuelto' AND ultima_actividad < (NOW() - INTERVAL 48 HOUR)"
    )
    db.commit()
    cursor.close()


@app.get("/whatsapp-casos")
def listar_casos_whatsapp(estado: str = None, categoria: str = None):
    db = _get_db()
    _auto_cerrar_casos_resueltos(db)
    cursor = db.cursor(dictionary=True)
    query = "SELECT * FROM whatsapp_casos WHERE 1=1"
    params = []
    if estado:
        query += " AND estado=%s"; params.append(estado)
    if categoria:
        query += " AND categoria=%s"; params.append(categoria)
    query += " ORDER BY ultima_actividad DESC"
    cursor.execute(query, tuple(params))
    rows = cursor.fetchall()
    for r in rows:
        for campo in ("creado_fecha", "ultima_actividad"):
            if r.get(campo) and hasattr(r[campo], "isoformat"):
                r[campo] = r[campo].isoformat()
    cursor.close()
    db.close()
    return rows


@app.get("/whatsapp-casos/{caso_id}")
def detalle_caso_whatsapp(caso_id: int):
    db = _get_db()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT * FROM whatsapp_casos WHERE id=%s", (caso_id,))
    caso = cursor.fetchone()
    if not caso:
        cursor.close(); db.close()
        raise HTTPException(status_code=404, detail="Caso no encontrado")
    for campo in ("creado_fecha", "ultima_actividad"):
        if caso.get(campo) and hasattr(caso[campo], "isoformat"):
            caso[campo] = caso[campo].isoformat()
    cursor.execute("SELECT * FROM whatsapp_mensajes WHERE caso_id=%s ORDER BY fecha ASC", (caso_id,))
    mensajes = cursor.fetchall()
    for m in mensajes:
        if m.get('fecha') and hasattr(m['fecha'], 'isoformat'):
            m['fecha'] = m['fecha'].isoformat()
    caso['mensajes'] = mensajes
    cursor.close()
    db.close()
    return caso


@app.get("/whatsapp-casos/mensajes-por-conversacion/{conversation_id}")
def mensajes_por_conversacion(conversation_id: str):
    """El bot la usa para reconstruir el hilo de soporte IA (lib/aiSupport.js)
    cuando el proceso se reinicia (deploy) y pierde las sesiones en memoria —
    sin esto, cada redeploy hacía que volviera a preguntar lo ya respondido."""
    db = _get_db()
    cursor = db.cursor(dictionary=True)
    cursor.execute(
        "SELECT id FROM whatsapp_casos WHERE conversation_id=%s AND estado NOT IN ('cerrado','resuelto') "
        "ORDER BY id DESC LIMIT 1",
        (conversation_id,)
    )
    caso = cursor.fetchone()
    if not caso:
        cursor.close(); db.close()
        return {"mensajes": []}
    cursor.execute(
        "SELECT direccion, texto FROM whatsapp_mensajes WHERE caso_id=%s ORDER BY fecha DESC LIMIT 40",
        (caso['id'],)
    )
    mensajes = list(reversed(cursor.fetchall()))
    cursor.close()
    db.close()
    return {"mensajes": mensajes}


@app.put("/whatsapp-casos/{caso_id}/estado")
def actualizar_estado_caso_whatsapp(caso_id: int, data: dict = Body(...)):
    estado = data.get('estado', '').strip()
    if estado not in ESTADOS_CASO:
        raise HTTPException(status_code=400, detail=f"estado inválido. Valores: {', '.join(ESTADOS_CASO)}")
    db = _get_db()
    cursor = db.cursor()
    cursor.execute("UPDATE whatsapp_casos SET estado=%s WHERE id=%s", (estado, caso_id))
    db.commit()
    affected = cursor.rowcount
    cursor.close()
    db.close()
    if affected == 0:
        raise HTTPException(status_code=404, detail="Caso no encontrado")
    return {"message": "Estado actualizado", "id": caso_id, "estado": estado}


@app.put("/whatsapp-casos/{caso_id}/categoria")
def actualizar_categoria_caso_whatsapp(caso_id: int, data: dict = Body(...)):
    categoria = data.get('categoria', '').strip()
    if categoria not in CATEGORIAS_CASO:
        raise HTTPException(status_code=400, detail=f"categoria inválida. Valores: {', '.join(CATEGORIAS_CASO)}")
    db = _get_db()
    cursor = db.cursor()
    cursor.execute("UPDATE whatsapp_casos SET categoria=%s WHERE id=%s", (categoria, caso_id))
    db.commit()
    affected = cursor.rowcount
    cursor.close()
    db.close()
    if affected == 0:
        raise HTTPException(status_code=404, detail="Caso no encontrado")
    return {"message": "Categoría actualizada", "id": caso_id, "categoria": categoria}


@app.put("/whatsapp-casos/{caso_id}/asignar")
def asignar_caso_whatsapp(caso_id: int, data: dict = Body(...)):
    atendido_por = data.get('atendido_por', '').strip()
    db = _get_db()
    cursor = db.cursor()
    cursor.execute("UPDATE whatsapp_casos SET atendido_por=%s WHERE id=%s", (atendido_por or None, caso_id))
    db.commit()
    affected = cursor.rowcount
    cursor.close()
    db.close()
    if affected == 0:
        raise HTTPException(status_code=404, detail="Caso no encontrado")
    return {"message": "Caso asignado", "id": caso_id, "atendido_por": atendido_por or None}


@app.post("/whatsapp-casos/{caso_id}/ticket")
def crear_ticket_caso_whatsapp(caso_id: int):
    """El bot de soporte IA llama esto una sola vez, al escalar el caso.
    ticket_number es AUTO_INCREMENT de whatsapp_tickets (arranca en 1992)."""
    db = _get_db()
    cursor = db.cursor()
    cursor.execute("INSERT INTO whatsapp_tickets (caso_id) VALUES (%s)", (caso_id,))
    db.commit()
    ticket_number = cursor.lastrowid
    cursor.close()
    db.close()
    return {"ticket_number": ticket_number}


@app.put("/whatsapp-casos/{caso_id}/nombre-contacto")
def renombrar_contacto_whatsapp(caso_id: int, data: dict = Body(...)):
    """Le pone/edita el nombre del contacto a mano desde el panel Vue —
    igual que guardar un contacto nuevo en WhatsApp. El teléfono no cambia,
    y el nombre se aplica a TODOS los casos de ese mismo número (es del
    contacto, no de un caso en particular)."""
    nombre_contacto = data.get('nombre_contacto', '').strip()
    db = _get_db()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT telefono FROM whatsapp_casos WHERE id=%s", (caso_id,))
    row = cursor.fetchone()
    if not row:
        cursor.close(); db.close()
        raise HTTPException(status_code=404, detail="Caso no encontrado")
    cursor2 = db.cursor()
    cursor2.execute(
        "UPDATE whatsapp_casos SET nombre_contacto=%s WHERE telefono=%s",
        (nombre_contacto or None, row['telefono'])
    )
    db.commit()
    cursor2.close()
    cursor.close()
    db.close()
    return {"message": "Contacto renombrado", "telefono": row['telefono'], "nombre_contacto": nombre_contacto or None}


@app.post("/whatsapp-casos/{caso_id}/responder")
def responder_caso_whatsapp_humano(caso_id: int, data: dict = Body(...)):
    """Un humano contesta directo por WhatsApp desde el panel Vue, saltándose
    a la IA. Manda el mensaje directo a Zernio (mismo API que usa el bot) y
    marca el caso como intervenido para que el bot deje de responder solo."""
    texto = (data.get('texto') or '').strip()
    if not texto:
        raise HTTPException(status_code=400, detail="Se requiere 'texto'")

    db = _get_db()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT telefono, conversation_id, account_id FROM whatsapp_casos WHERE id=%s", (caso_id,))
    caso = cursor.fetchone()
    if not caso:
        cursor.close(); db.close()
        raise HTTPException(status_code=404, detail="Caso no encontrado")
    if not caso.get("conversation_id") or not caso.get("account_id"):
        cursor.close(); db.close()
        raise HTTPException(status_code=400, detail="Este caso todavía no tiene conversación de WhatsApp asociada (espera un mensaje nuevo del cliente)")

    zernio_key = os.getenv("ZERNIO_API_KEY", "")
    if not zernio_key:
        cursor.close(); db.close()
        raise HTTPException(status_code=500, detail="ZERNIO_API_KEY no configurado en .env")

    import requests as _req
    try:
        resp = _req.post(
            f"https://zernio.com/api/v1/inbox/conversations/{caso['conversation_id']}/messages",
            files={"accountId": (None, caso["account_id"]), "message": (None, texto)},
            headers={"Authorization": f"Bearer {zernio_key}"},
            timeout=15,
        )
        if resp.status_code != 200:
            raise Exception(f"Zernio respondió {resp.status_code}: {resp.text[:200]}")
    except Exception as e:
        cursor.close(); db.close()
        raise HTTPException(status_code=502, detail=f"No se pudo enviar el mensaje por WhatsApp: {e}")

    cursor2 = db.cursor()
    cursor2.execute(
        "UPDATE whatsapp_casos SET intervencion_humana=1, ultima_actividad=NOW() WHERE id=%s",
        (caso_id,)
    )
    cursor2.execute(
        "INSERT INTO whatsapp_mensajes (caso_id, direccion, autor, texto) VALUES (%s, 'out', 'humano', %s)",
        (caso_id, texto)
    )
    db.commit()
    cursor2.close()
    cursor.close()
    db.close()
    return {"message": "Mensaje enviado", "id": caso_id, "intervencion_humana": True}


@app.put("/whatsapp-casos/{caso_id}/reactivar-ia")
def reactivar_ia_caso_whatsapp(caso_id: int):
    db = _get_db()
    cursor = db.cursor()
    cursor.execute("UPDATE whatsapp_casos SET intervencion_humana=0 WHERE id=%s", (caso_id,))
    db.commit()
    affected = cursor.rowcount
    cursor.close()
    db.close()
    if affected == 0:
        raise HTTPException(status_code=404, detail="Caso no encontrado")
    return {"message": "IA reactivada", "id": caso_id, "intervencion_humana": False}