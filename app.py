import base64
from datetime import datetime
from email.message import EmailMessage
import html
import io
import math
import os
import re
import smtplib

import pandas as pd
import requests
import streamlit as st
import streamlit.components.v1 as components
from supabase import create_client
from weasyprint import HTML

st.set_page_config(page_title="Cotizador Avanzado", layout="wide")


# --- OBTENER VARIABLES DE ENTORNO DE FORMA SEGURA ---
def get_secret(key_name, default_val=""):
    val = os.environ.get(key_name)
    if val:
        return str(val).strip()
    try:
        if key_name in st.secrets:
            return str(st.secrets[key_name]).strip()
    except Exception:
        pass
    return str(default_val).strip()


def normalizar_supabase_url(raw_url: str) -> str:
    url = (raw_url or "").strip().strip('"').strip("'")
    if url and not url.startswith("http"):
        url = f"https://{url}"
    return url.rstrip("/")


ADMIN_PASSWORD = get_secret("ADMIN_PASSWORD")
ADMIN_USER = "GF"
ADMIN_NAME = "Gian-Franco Rossi"
DOLAR_DEFAULT = 961.61

# Usuarios exclusivos del cotizador (sin acceso a Estadística ni Panel Administrador)
USUARIOS_COTIZADOR = {
    "MR": {"clave": "123", "nombre": "Mauricio Rossi"},
    "JC": {"clave": "123", "nombre": "Julio Cortes"},
}

NOMBRES_USUARIOS = {
    "MR": "Mauricio Rossi",
    "JC": "Julio Cortes",
    "GF": "Gian-Franco Rossi",
}


def obtener_info_usuario_actual() -> tuple[str, str]:
    """Devuelve (codigo, nombre_completo) del usuario autenticado o ('', '')."""
    if st.session_state.admin_autenticado:
        return ADMIN_USER, ADMIN_NAME
    cod = st.session_state.usuario_cotizador
    if cod and cod in USUARIOS_COTIZADOR:
        return cod, USUARIOS_COTIZADOR[cod]["nombre"]
    return "", ""


def inferir_usuario_desde_presupuesto(presupuesto: dict) -> tuple[str, str]:
    """Obtiene (codigo, nombre) desde el registro o infiere desde `rep_ventas` para datos antiguos."""
    cod = str(presupuesto.get("usuario_codigo") or "").strip().upper()
    nom = str(presupuesto.get("usuario_nombre") or "").strip()

    if cod in NOMBRES_USUARIOS:
        return cod, nom or NOMBRES_USUARIOS[cod]

    rep = str(presupuesto.get("rep_ventas") or "").strip()
    rep_upper = rep.upper()
    for k, v in NOMBRES_USUARIOS.items():
        if rep_upper == k or v.upper() in rep_upper:
            return k, v

    if nom:
        return cod or "OTRO", nom
    if rep:
        return rep_upper[:6], rep
    return "SIN_ASIGNAR", "Sin asignar"


# --- 1. INICIALIZAR SUPABASE ---
@st.cache_resource
def init_supabase():
    url = normalizar_supabase_url(get_secret("SUPABASE_URL"))
    key = get_secret("SUPABASE_KEY").replace("\n", "").replace("\r", "").strip()

    if not url or not key:
        st.error(
            "⚠️ Faltan las credenciales de Supabase. Configura SUPABASE_URL y SUPABASE_KEY en las variables de entorno."
        )
        st.stop()

    try:
        return create_client(url, key)
    except Exception as e:
        st.error(f"Error al conectar con Supabase: {e}")
        st.stop()


supabase = init_supabase()


# --- 1.1. FUNCIONES DE PDF, STORAGE, CORREO SMTP Y WHATSAPP CLOUD API ---
def normalizar_telefono_wa(telefono: str, codigo_pais_default: str = "56") -> str:
    digits = re.sub(r"\D", "", telefono or "")
    if not digits:
        return ""
    if digits.startswith("00"):
        digits = digits[2:]
    if len(digits) == 9 and digits.startswith("9"):
        return f"{codigo_pais_default}{digits}"
    return digits


def generar_pdf_cotizacion(cliente: dict, carrito: list[dict], meta_doc: dict) -> bytes:
    """Genera el PDF de cotización en memoria con WeasyPrint (CSS limpio compatible)."""
    esc = lambda v: html.escape(str(v or "")).replace("\n", "<br>")

    filas_html = []
    total_neto = 0.0
    for item in carrito:
        cant = float(item.get("Cant.", item.get("cantidad", 1)) or 1)
        neto_item = float(item.get("Neto (CLP)", item.get("neto_clp", 0.0)) or 0.0)
        total_neto += neto_item
        valor_unit = neto_item / cant if cant else neto_item
        desc_txt = str(item.get("Descuento", item.get("descuento", "0.0%")))
        desc_limpio = desc_txt.replace("%", "").strip()
        try:
            es_cero = float(desc_limpio) == 0.0
        except ValueError:
            es_cero = False
        desc_sufijo = "" if es_cero else f" (Dscto. {esc(desc_txt)})"
        desc_raw = item.get("Descripción", item.get("descripcion", ""))
        cant_fmt = f"{int(cant)}" if cant.is_integer() else f"{cant:g}"
        filas_html.append(
            f"""
            <tr>
              <td class="tc">{esc(cant_fmt)}</td>
              <td>{esc(desc_raw)}{desc_sufijo}</td>
              <td class="tr">{_fmt_clp(valor_unit)}</td>
              <td class="tr">{_fmt_clp(neto_item)}</td>
            </tr>
            """
        )

    total_iva = total_neto * 0.19
    total_final = total_neto + total_iva
    pres_nro = esc(meta_doc.get("pres_nro", ""))
    fsc_nro = esc(meta_doc.get("fsc_nro", ""))
    fecha_str = esc(meta_doc.get("fecha", datetime.now().strftime("%d-%m-%Y")))
    comuna_str = esc(meta_doc.get("comuna", ""))
    giro_str = esc(meta_doc.get("giro", ""))
    ciudad_str = esc(meta_doc.get("ciudad", ""))
    rep_ventas_str = esc(meta_doc.get("rep_ventas", ""))
    vendedor_str = esc(
        meta_doc.get("vendedor")
        or meta_doc.get("usuario_nombre")
        or meta_doc.get("rep_ventas")
        or ""
    )
    obs_str = esc(
        meta_doc.get("observaciones", "Plazo de entrega por confirmar con la orden de compra")
    )

    html_pdf = f"""<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8">
  <style>
    @page {{ size: letter portrait; margin: 10mm; }}
    body {{ font-family: Arial, Helvetica, sans-serif; font-size: 11px; color: #000; margin: 0; }}
    .box {{ border: 1.5px solid #000; padding: 8px 10px; margin-bottom: 8px; }}
    .header-table {{ width: 100%; border-collapse: collapse; }}
    .header-table td {{ vertical-align: middle; }}
    .badge {{ border: 1px solid #000; background: #e5e7eb; padding: 4px 6px; font-weight: bold; margin-bottom: 5px; font-size: 11px; }}
    .info-table {{ width: 100%; border-collapse: collapse; }}
    .info-table td {{ padding: 2px 4px; vertical-align: top; }}
    .titulo {{ border: 1.5px solid #000; background: #f9fafb; text-align: center; font-weight: bold; padding: 5px; margin-bottom: 8px; }}
    .items {{ width: 100%; border-collapse: collapse; border: 1.5px solid #000; }}
    .items th {{ background: #f3f4f6; border: 1px solid #000; padding: 6px; font-weight: bold; }}
    .items td {{ border-left: 1px solid #000; border-right: 1px solid #000; border-bottom: 1px solid #d1d5db; padding: 5px 6px; }}
    .tc {{ text-align: center; }}
    .tr {{ text-align: right; }}
    .totales-wrap {{ width: 100%; border-collapse: collapse; border: 1.5px solid #000; border-top: none; }}
    .totales-table {{ width: 220px; border-collapse: collapse; margin-left: auto; border-left: 1.5px solid #000; }}
    .totales-table td {{ border-bottom: 1px solid #000; padding: 4px 8px; }}
    .totales-table .lbl {{ background: #f9fafb; font-weight: bold; border-right: 1px solid #000; }}
    .totales-table .final td {{ background: #f3f4f6; font-weight: bold; border-bottom: none; }}
    .obs {{ border: 1.5px solid #000; border-top: none; padding: 8px 10px; min-height: 45px; margin-bottom: 12px; }}
    .firma {{ width: 310px; border: 1.5px solid #000; }}
    .firma-body {{ padding: 8px 10px; line-height: 1.9; }}
    .firma-foot {{ background: #000; color: #fff; text-align: center; font-weight: bold; padding: 4px; font-size: 10px; letter-spacing: 0.5px; }}
  </style>
</head>
<body>
  <div class="box">
    <table class="header-table">
      <tr>
        <td style="width:28%;">
          <div style="font-size:18px; font-weight:bold; color:#0b6b3a;">mecanica plastica</div>
          <div style="font-size:10px; font-weight:bold; letter-spacing:0.5px;">PLASTICOS TECNICOS</div>
        </td>
        <td style="width:44%; text-align:center;">
          <div style="font-size:13px; font-weight:bold;">MECANICA PLASTICA LIMITADA</div>
          <div>Avda. Vicuña Mackenna Nº 1509 - 1511</div>
          <div>Santiago &bull; Fono: 223464400</div>
          <div>RUT: 83.048.600-3</div>
        </td>
        <td style="width:28%;">
          <div class="badge">PRES Nº: {pres_nro}</div>
          <div class="badge" style="margin-bottom:0;">FSC Nº: {fsc_nro}</div>
        </td>
      </tr>
    </table>
  </div>

  <div class="box">
    <table class="info-table">
      <tr>
        <td style="width:14%;"><b>Fecha</b></td><td style="width:40%;">: {fecha_str}</td>
        <td style="width:14%;"></td><td style="width:32%;"></td>
      </tr>
      <tr>
        <td><b>Señor (es)</b></td><td>: {esc(cliente.get("razon_social", ""))}</td>
        <td><b>RUT</b></td><td>: {esc(cliente.get("rut", ""))}</td>
      </tr>
      <tr>
        <td><b>Atención</b></td><td>: {esc(cliente.get("atencion", ""))}</td>
        <td><b>Giro</b></td><td>: {giro_str}</td>
      </tr>
      <tr>
        <td><b>Dirección</b></td><td>: {esc(cliente.get("direccion", ""))}</td>
        <td><b>Ciudad</b></td><td>: {ciudad_str}</td>
      </tr>
      <tr>
        <td><b>Comuna</b></td><td>: {comuna_str}</td>
        <td><b>Rep Ventas</b></td><td>: {rep_ventas_str}</td>
      </tr>
      <tr>
        <td><b>Fono</b></td><td>: {esc(cliente.get("fono", ""))}</td>
        <td></td><td></td>
      </tr>
    </table>
  </div>

  <div class="titulo">Nos es grato cotizar(les) lo siguiente</div>

  <table class="items">
    <thead>
      <tr>
        <th style="width:12%;">Cantidad</th>
        <th style="width:56%;">Descripción</th>
        <th style="width:16%;">Valor Unit</th>
        <th style="width:16%;">Total</th>
      </tr>
    </thead>
    <tbody>
      {"".join(filas_html)}
    </tbody>
  </table>

  <table class="totales-wrap">
    <tr>
      <td style="padding:0;">
        <table class="totales-table">
          <tr><td class="lbl">NETO :</td><td class="tr">{_fmt_clp(total_neto)}</td></tr>
          <tr><td class="lbl">IVA :</td><td class="tr">{_fmt_clp(total_iva)}</td></tr>
          <tr class="final"><td class="lbl">TOTAL :</td><td class="tr">{_fmt_clp(total_final)}</td></tr>
        </table>
      </td>
    </tr>
  </table>

  <div class="obs"><b>Observaciones:</b> {obs_str}</div>

  <div class="firma">
    <div class="firma-body">
      Nombre : ........................................<br>
      RUT : ...........................................<br>
      Fecha : .........................................<br>
      Firma : .........................................
    </div>
    <div class="firma-foot">APROBACION DEL CLIENTE</div>
  </div>
  <div style="margin-top:6px; font-weight:bold; font-size:10px;">Vendedor: {vendedor_str}</div>
</body>
</html>"""

    return HTML(string=html_pdf).write_pdf()


def subir_pdf_supabase_storage(pdf_bytes: bytes, filename: str, bucket: str = "cotizaciones") -> str:
    path = f"pdfs/{filename}"
    supabase.storage.from_(bucket).upload(
        path=path,
        file=pdf_bytes,
        file_options={"content-type": "application/pdf", "upsert": "true"},
    )
    return supabase.storage.from_(bucket).get_public_url(path)


def enviar_correo_cotizacion_pdf(
    destinatario: str,
    asunto: str,
    cuerpo: str,
    pdf_bytes: bytes,
    filename: str,
) -> tuple[bool, str]:
    host = get_secret("SMTP_HOST")
    port = int(get_secret("SMTP_PORT", "587") or "587")
    user = get_secret("SMTP_USER")
    password = get_secret("SMTP_PASS")
    sender = get_secret("SMTP_FROM", user)

    if not all([host, user, password, sender]):
        return False, "Faltan credenciales SMTP en Secrets."

    msg = EmailMessage()
    msg["Subject"] = asunto
    msg["From"] = sender
    msg["To"] = destinatario
    msg.set_content(cuerpo)
    msg.add_attachment(pdf_bytes, maintype="application", subtype="pdf", filename=filename)

    try:
        with smtplib.SMTP(host, port, timeout=30) as server:
            server.starttls()
            server.login(user, password)
            server.send_message(msg)
        return True, "Correo enviado correctamente."
    except Exception as exc:
        return False, f"Error SMTP: {exc}"


def enviar_whatsapp_documento_pdf(
    telefono: str,
    pdf_url: str,
    filename: str,
    caption: str = "",
) -> tuple[bool, str]:
    phone_id = get_secret("WA_PHONE_NUMBER_ID")
    token = get_secret("WA_ACCESS_TOKEN")
    api_version = get_secret("WA_API_VERSION", "v21.0")
    to_phone = normalizar_telefono_wa(telefono)

    if not all([phone_id, token, to_phone]):
        return False, "Faltan credenciales de WhatsApp Cloud API o el teléfono no es válido."

    url = f"https://graph.facebook.com/{api_version}/{phone_id}/messages"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    payload = {
        "messaging_product": "whatsapp",
        "to": to_phone,
        "type": "document",
        "document": {
            "link": pdf_url,
            "filename": filename,
            "caption": caption[:1024],
        },
    }

    try:
        resp = requests.post(url, headers=headers, json=payload, timeout=30)
        if resp.status_code in (200, 201):
            return True, "WhatsApp enviado correctamente."
        return False, f"Error WA ({resp.status_code}): {resp.text}"
    except Exception as exc:
        return False, f"Excepción WA: {exc}"


def mostrar_visor_y_descarga_pdf(pdf_bytes: bytes, filename: str, key_suffix: str = "") -> None:
    st.download_button(
        label="⬇️ Descargar Cotización en PDF",
        data=io.BytesIO(pdf_bytes),
        file_name=filename,
        mime="application/pdf",
        key=f"dl_pdf_{key_suffix}",
    )
    b64_pdf = base64.b64encode(pdf_bytes).decode("utf-8")
    iframe = (
        f'<iframe src="data:application/pdf;base64,{b64_pdf}" '
        f'width="100%" height="680" type="application/pdf"></iframe>'
    )
    st.markdown(iframe, unsafe_allow_html=True)


# --- 2. CONFIGURACIÓN GLOBAL (DÓLAR OBSERVADO EN SUPABASE) ---
@st.cache_data(ttl=60)
def obtener_dolar_observado() -> float:
    try:
        res = (
            supabase.table("configuracion_sistema")
            .select("valor_numerico")
            .eq("clave", "dolar_observado")
            .limit(1)
            .execute()
        )
        if res.data and res.data[0].get("valor_numerico") is not None:
            return float(res.data[0]["valor_numerico"])
    except Exception as e:
        st.warning(f"No se pudo leer el dólar desde Supabase; usando valor por defecto: {e}")
    return DOLAR_DEFAULT


def actualizar_dolar_observado(nuevo_dolar: float) -> bool:
    try:
        res = (
            supabase.table("configuracion_sistema")
            .upsert(
                {
                    "clave": "dolar_observado",
                    "valor_numerico": float(nuevo_dolar),
                    "valor_texto": "Dólar observado CLP",
                },
                on_conflict="clave",
            )
            .execute()
        )
        obtener_dolar_observado.clear()
        return bool(res.data)
    except Exception as e:
        st.error(f"Error al guardar el dólar observado en Supabase: {e}")
        return False


# --- 3. CARGAR MATERIALES Y DENSIDADES ---
DENSIDADES_MATERIALES = {
    "HMW": 0.96,
    "PA-6": 1.14,
    "POLIPROPILENO": 0.92,
    "POM": 1.42,
    "PTFE": 2.16,
    "OTRO": 1.00,
}


@st.cache_data
def cargar_estructura_materiales():
    try:
        res = supabase.table("materiales_precios").select("*").execute()
        data = res.data or []

        estructura = {}
        precios_base_dict = {}

        for item in data:
            mat = item["material"]
            fmt = item["formato"]
            precio = item["precio_base_usd"]

            if mat not in estructura:
                estructura[mat] = {
                    "densidad": DENSIDADES_MATERIALES.get(mat, 1.0),
                    "formatos": [],
                }
            if fmt not in estructura[mat]["formatos"]:
                estructura[mat]["formatos"].append(fmt)

            precios_base_dict[(mat, fmt)] = float(precio)

        return estructura, precios_base_dict, pd.DataFrame(data)
    except Exception as e:
        st.error(f"Error al cargar materiales desde Supabase: {e}")
        return {}, {}, pd.DataFrame()


ESTRUCTURA_MATERIALES, PRECIOS_BASE_DB, DF_MATERIALES_RAW = cargar_estructura_materiales()


def extraer_color_variante(formato: str, descripcion: str = "") -> str:
    """Extrae un color o variante legible a partir del formato o descripción."""
    fuente = f"{formato or ''} {descripcion or ''}".upper()
    colores_conocidos = [
        "NEGRO",
        "BLANCO",
        "ROJO",
        "AZUL",
        "VERDE",
        "AMARILLO",
        "GRIS",
        "NARANJA",
        "CELESTE",
        "CAFÉ",
        "CAFE",
        "NATURAL",
        "COLOR",
    ]
    for c in colores_conocidos:
        if re.search(rf"\b{re.escape(c)}\b", fuente):
            return c.title()
    fmt_limpio = (formato or "").strip()
    return fmt_limpio if fmt_limpio else "Estándar"


def extraer_medidas_desde_descripcion(descripcion: str) -> str:
    """Extrae la sección de medidas desde la descripción si no viene explícita."""
    if not descripcion:
        return "No especificada"
    m_plancha = re.search(r"(\d+(?:\.\d+)?mm\s*\[[^\]]+\])", descripcion)
    if m_plancha:
        return m_plancha.group(1).strip()
    m_barra = re.search(r"(Ø\d+(?:\.\d+)?mm\s*x\s*\d+(?:\.\d+)?cm)", descripcion)
    if m_barra:
        return m_barra.group(1).strip()
    return "No especificada"


def extraer_espesor_o_diametro(medidas: str, descripcion: str = "") -> str:
    """Extrae el espesor (ej. '20.0mm') o diámetro (ej. 'Ø60.0mm') para filtrado."""
    fuente = f"{medidas or ''} {descripcion or ''}"
    m_diam = re.search(r"(Ø\s*\d+(?:\.\d+)?\s*mm)", fuente, flags=re.IGNORECASE)
    if m_diam:
        return m_diam.group(1).replace(" ", "")
    m_esp = re.search(r"(\d+(?:\.\d+)?\s*mm)", fuente, flags=re.IGNORECASE)
    if m_esp:
        return m_esp.group(1).replace(" ", "")
    return "No especificado"


def estimar_kg_desde_item_antiguo(it: dict) -> float:
    """Estima kilos para ítems guardados antes de registrar `kg_totales`."""
    if it.get("kg_totales") is not None:
        try:
            return float(it["kg_totales"])
        except (TypeError, ValueError):
            pass

    cant = float(it.get("cantidad", 1) or 1)
    desc = str(it.get("descripcion", ""))
    mat = str(it.get("material", "")).upper()
    if not mat:
        for m in DENSIDADES_MATERIALES:
            if re.search(rf"\b{re.escape(m)}\b", desc.upper()):
                mat = m
                break
    densidad = DENSIDADES_MATERIALES.get(mat, 1.0)

    m_barra = re.search(r"Ø(\d+(?:\.\d+)?)mm\s*x\s*(\d+(?:\.\d+)?)cm", desc)
    if m_barra:
        diam = float(m_barra.group(1))
        largo_cm = float(m_barra.group(2))
        kg_metro = ((diam * 1.035) ** 2) * (math.pi / 4.0) * densidad * 1000.0 / 1000000.0
        return round(kg_metro * (largo_cm / 100.0) * cant, 3)

    m_plancha = re.search(
        r"(\d+(?:\.\d+)?)mm\s*\[(\d+(?:\.\d+)?)cm\s*x\s*(\d+(?:\.\d+)?)cm\]", desc
    )
    if m_plancha:
        esp = float(m_plancha.group(1))
        ancho_cm = float(m_plancha.group(2))
        largo_cm = float(m_plancha.group(3))
        kg_item = (esp * 1.035) * (ancho_cm * 10.0) * (largo_cm * 10.0) * densidad / 1000000.0
        return round(kg_item * cant, 3)

    return 0.0


# --- 4. FUNCIONES DE CLIENTES, DESCUENTOS Y PRESUPUESTOS ---
def obtener_clientes_todos() -> list[dict]:
    try:
        res = supabase.table("clientes").select("*").order("razon_social").execute()
        return res.data or []
    except Exception as e:
        st.error(f"Error al cargar clientes: {e}")
        return []


def construir_matriz_descuentos_cliente(cliente_rut: str) -> pd.DataFrame:
    """Cruza todos los (material, formato) disponibles con los descuentos guardados del cliente."""
    descuentos_actuales = {}
    try:
        res = (
            supabase.table("descuentos_cliente")
            .select("material, tipo_formato, descuento_porcentaje")
            .eq("cliente_rut", cliente_rut)
            .execute()
        )
        for row in res.data or []:
            descuentos_actuales[(row["material"], row["tipo_formato"])] = float(
                row.get("descuento_porcentaje") or 0.0
            )
    except Exception as e:
        st.error(f"Error al consultar descuentos del cliente: {e}")

    filas = []
    for mat, info in ESTRUCTURA_MATERIALES.items():
        for fmt in info["formatos"]:
            precio_usd = float(PRECIOS_BASE_DB.get((mat, fmt), 0.0))
            desc_pct = descuentos_actuales.get((mat, fmt), 0.0)
            filas.append(
                {
                    "material": mat,
                    "subcategoria_formato": fmt,
                    "precio_base_usd": precio_usd,
                    "descuento_porcentaje": desc_pct,
                }
            )

    return pd.DataFrame(filas)


def guardar_descuentos_cliente_lote(cliente_rut: str, df_editado: pd.DataFrame, df_original: pd.DataFrame) -> int:
    """Guarda únicamente las filas cuyo descuento cambió."""
    cambios = 0
    for idx, row in df_editado.iterrows():
        nuevo_desc = float(row["descuento_porcentaje"])
        desc_orig = float(df_original.loc[idx, "descuento_porcentaje"])

        if round(nuevo_desc, 4) != round(desc_orig, 4):
            payload = {
                "cliente_rut": cliente_rut,
                "material": row["material"],
                "tipo_formato": row["subcategoria_formato"],
                "descuento_porcentaje": nuevo_desc,
            }
            supabase.table("descuentos_cliente").upsert(
                payload, on_conflict="cliente_rut,material,tipo_formato"
            ).execute()
            cambios += 1
    return cambios


def guardar_presupuesto_cliente(
    cliente_rut: str,
    carrito: list[dict],
    dolar_valor: float,
    meta_doc: dict,
) -> dict | None:
    """Inserta la cotización en `presupuestos` asociada al RUT del cliente y devuelve el registro con `pres_nro`."""
    total_neto = sum(float(item.get("Neto (CLP)", 0.0) or 0.0) for item in carrito)
    total_iva = round(total_neto * 0.19, 2)
    total_final = round(total_neto + total_iva, 2)

    items_limpios = []
    for item in carrito:
        neto_item = float(item.get("Neto (CLP)", 0.0) or 0.0)
        cant_item = int(item.get("Cant.", 1) or 1)
        kg_unit = float(item.get("Kg Unit.", 0.0) or 0.0)
        kg_tot = float(item.get("Kg Totales", round(kg_unit * cant_item, 3)) or 0.0)
        desc_str = str(item.get("Descripción", ""))
        mat_val = str(item.get("Material", "") or "")
        fmt_val = str(item.get("Formato", "") or "")
        color_val = str(item.get("Color / Variante", "") or extraer_color_variante(fmt_val, desc_str))
        medidas_val = str(item.get("Medidas", "") or extraer_medidas_desde_descripcion(desc_str))
        esp_diam_val = str(
            item.get("Espesor / Diámetro", "") or extraer_espesor_o_diametro(medidas_val, desc_str)
        )

        items_limpios.append(
            {
                "descripcion": desc_str,
                "material": mat_val,
                "formato": fmt_val,
                "color_o_variante": color_val,
                "espesor_o_diametro": esp_diam_val,
                "medidas": medidas_val,
                "kg_unitarios": round(kg_unit, 3),
                "kg_totales": round(kg_tot, 3),
                "cantidad": cant_item,
                "descuento": str(item.get("Descuento", "0.0%")),
                "neto_clp": round(neto_item, 2),
                "iva_clp": round(neto_item * 0.19, 2),
                "total_clp": round(neto_item * 1.19, 2),
            }
        )

    usuario_cod = (meta_doc.get("usuario_codigo") or "").strip().upper() or None
    usuario_nom = (meta_doc.get("usuario_nombre") or "").strip() or None

    payload = {
        "cliente_rut": cliente_rut,
        "dolar_observado": float(dolar_valor),
        "fsc_nro": (meta_doc.get("fsc_nro") or "").strip() or None,
        "comuna": (meta_doc.get("comuna") or "").strip() or None,
        "giro": (meta_doc.get("giro") or "").strip() or None,
        "ciudad": (meta_doc.get("ciudad") or "").strip() or None,
        "rep_ventas": (meta_doc.get("rep_ventas") or "").strip() or usuario_nom,
        "observaciones": (meta_doc.get("observaciones") or "").strip() or None,
        "total_neto": round(total_neto, 2),
        "total_iva": total_iva,
        "total_final": total_final,
        "items": items_limpios,
        "venta_concretada": None,
        "usuario_codigo": usuario_cod,
        "usuario_nombre": usuario_nom,
    }

    try:
        res = supabase.table("presupuestos").insert(payload).execute()
    except Exception:
        payload.pop("usuario_codigo", None)
        payload.pop("usuario_nombre", None)
        res = supabase.table("presupuestos").insert(payload).execute()

    if res.data:
        return res.data[0]
    return None


def obtener_presupuestos_por_cliente(cliente_rut: str) -> list[dict]:
    try:
        res = (
            supabase.table("presupuestos")
            .select("*")
            .eq("cliente_rut", cliente_rut)
            .order("pres_nro", desc=True)
            .execute()
        )
        return res.data or []
    except Exception as e:
        st.error(f"Error al consultar cotizaciones del cliente {cliente_rut}: {e}")
        return []


def obtener_todos_los_presupuestos() -> list[dict]:
    try:
        res = supabase.table("presupuestos").select("*").order("pres_nro", desc=True).execute()
        return res.data or []
    except Exception as e:
        st.error(f"Error al consultar cotizaciones para estadísticas: {e}")
        return []


def actualizar_estado_venta(pres_nro: int, vendida: bool | None) -> bool:
    try:
        res = (
            supabase.table("presupuestos")
            .update({"venta_concretada": vendida})
            .eq("pres_nro", pres_nro)
            .execute()
        )
        return bool(res.data)
    except Exception as e:
        st.error(f"Error al actualizar estado de venta del PRES Nº {pres_nro}: {e}")
        return False


def eliminar_presupuesto(pres_nro: int) -> bool:
    try:
        res = (
            supabase.table("presupuestos")
            .delete()
            .eq("pres_nro", pres_nro)
            .execute()
        )
        return bool(res.data)
    except Exception as e:
        st.error(f"Error al eliminar el PRES Nº {pres_nro}: {e}")
        return False


def _formatear_estado_venta(valor) -> str:
    if valor is True:
        return "✅ Sí"
    if valor is False:
        return "❌ No"
    return "⏳ Pendiente"


# --- 5. EXPORTACIÓN COMERCIAL (FORMATO HTML IMPRIMIBLE) ---
def _fmt_clp(valor: float) -> str:
    return f"${valor:,.0f}".replace(",", ".")


def generar_html_cotizacion(
    cliente: dict,
    carrito: list[dict],
    meta_doc: dict,
) -> str:
    esc = lambda v: html.escape(str(v or "")).replace("\n", "<br>")

    filas_html = []
    total_neto = 0.0

    for item in carrito:
        cant = float(item.get("Cant.", item.get("cantidad", 1)) or 1)
        neto_item = float(item.get("Neto (CLP)", item.get("neto_clp", 0.0)) or 0.0)
        total_neto += neto_item
        valor_unit = neto_item / cant if cant else neto_item
        desc_txt = str(item.get("Descuento", item.get("descuento", "0.0%")))
        desc_limpio = desc_txt.replace("%", "").strip()
        try:
            es_cero = float(desc_limpio) == 0.0
        except ValueError:
            es_cero = False

        desc_sufijo = "" if es_cero else f" (Dscto. {esc(desc_txt)})"
        desc_raw = item.get("Descripción", item.get("descripcion", ""))
        desc_celda = f"{esc(desc_raw)}{desc_sufijo}"

        cant_fmt = f"{int(cant)}" if cant.is_integer() else f"{cant:g}"
        filas_html.append(
            f"""
            <tr class="border-b border-gray-300">
              <td class="border-right-thick py-1.5 px-2 text-center tabular-nums">{esc(cant_fmt)}</td>
              <td class="border-right-thick py-1.5 px-3">{desc_celda}</td>
              <td class="border-right-thick py-1.5 px-2.5 text-right tabular-nums">{_fmt_clp(valor_unit)}</td>
              <td class="py-1.5 px-2.5 text-right tabular-nums">{_fmt_clp(neto_item)}</td>
            </tr>
            """
        )

    filas_html.append(
        """
        <tr class="h-full">
          <td class="border-right-thick min-h-[180px]">&nbsp;</td>
          <td class="border-right-thick">&nbsp;</td>
          <td class="border-right-thick">&nbsp;</td>
          <td>&nbsp;</td>
        </tr>
        """
    )

    total_iva = total_neto * 0.19
    total_final = total_neto + total_iva
    cuerpo_tabla = "\n".join(filas_html)

    pres_nro = esc(meta_doc.get("pres_nro", ""))
    fsc_nro = esc(meta_doc.get("fsc_nro", ""))
    fecha_str = esc(meta_doc.get("fecha", datetime.now().strftime("%d-%m-%Y")))
    comuna_str = esc(meta_doc.get("comuna", ""))
    giro_str = esc(meta_doc.get("giro", ""))
    ciudad_str = esc(meta_doc.get("ciudad", ""))
    rep_ventas_str = esc(meta_doc.get("rep_ventas", ""))
    vendedor_str = esc(
        meta_doc.get("vendedor")
        or meta_doc.get("usuario_nombre")
        or meta_doc.get("rep_ventas")
        or ""
    )
    obs_str = esc(
        meta_doc.get(
            "observaciones",
            "Plazo de entrega por confirmar con la orden de compra",
        )
    )

    return f"""<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Cotización N° {pres_nro} - Mecánica Plástica Limitada</title>
  <script src="https://cdn.tailwindcss.com"></script>
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
  <style>
    body {{
      font-family: Arial, Helvetica, sans-serif;
      -webkit-print-color-adjust: exact !important;
      print-color-adjust: exact !important;
    }}
    .ui-font {{ font-family: 'Inter', sans-serif; }}
    .letter-sheet {{
      width: 215.9mm; min-height: 279.4mm; background: #ffffff;
      box-shadow: 0 10px 25px -5px rgba(0,0,0,0.15), 0 8px 10px -6px rgba(0,0,0,0.1);
      padding: 12mm 14mm; box-sizing: border-box; display: flex; flex-direction: column;
    }}
    .box-border-thick {{ border: 1.5px solid #000000; }}
    .border-bottom-thick {{ border-bottom: 1.5px solid #000000; }}
    .border-top-thick {{ border-top: 1.5px solid #000000; }}
    .border-left-thick {{ border-left: 1.5px solid #000000; }}
    .border-right-thick {{ border-right: 1.5px solid #000000; }}
    @media print {{
      @page {{ size: letter portrait; margin: 8mm; }}
      body {{ background: #ffffff !important; padding: 0 !important; margin: 0 !important; }}
      .no-print {{ display: none !important; }}
      .sheet-wrapper {{ padding: 0 !important; margin: 0 !important; display: block !important; }}
      .letter-sheet {{ width: 100%; min-height: 262mm; box-shadow: none !important; padding: 4mm 6mm; margin: 0 auto; }}
    }}
    @media screen and (max-width: 840px) {{
      .sheet-wrapper {{ overflow-x: auto; justify-content: flex-start; }}
    }}
  </style>
</head>
<body class="bg-slate-200 text-black min-h-screen flex flex-col">
  <header class="no-print ui-font sticky top-0 z-50 bg-slate-900 text-white border-b border-slate-700 shadow-md">
    <div class="max-w-5xl mx-auto px-4 py-3 flex flex-wrap items-center justify-between gap-3">
      <div class="flex items-center gap-3">
        <div class="w-8 h-8 rounded-lg bg-emerald-600 flex items-center justify-center font-bold text-sm">MP</div>
        <div>
          <h1 class="text-sm font-semibold leading-tight">Vista Previa: FORMATO COTIZACION.xls</h1>
          <p class="text-xs text-slate-400">Mecánica Plástica Limitada &bull; Formato Carta</p>
        </div>
      </div>
      <div class="flex items-center gap-2.5">
        <span id="copyFeedback" class="hidden text-xs font-medium text-emerald-400 bg-emerald-950/80 border border-emerald-700 px-2.5 py-1.5 rounded-lg">¡Código HTML copiado!</span>
        <button type="button" onclick="copyHtmlCode()" class="inline-flex items-center gap-2 px-3.5 py-2 text-xs font-medium bg-slate-800 hover:bg-slate-700 text-slate-100 border border-slate-600 rounded-lg cursor-pointer">Copiar HTML</button>
        <button type="button" onclick="window.print()" class="inline-flex items-center gap-2 px-4 py-2 text-xs font-semibold bg-emerald-600 hover:bg-emerald-500 text-white rounded-lg cursor-pointer">Imprimir / Guardar PDF</button>
      </div>
    </div>
  </header>

  <main class="sheet-wrapper flex-1 flex justify-center items-start py-6 px-4">
    <article id="quotationDocument" class="letter-sheet text-[11.5px] leading-[1.35] text-black select-text">
      <section class="box-border-thick flex justify-between items-center px-3 py-2 mb-2.5 gap-3">
        <div class="w-[175px] h-[82px] flex items-center justify-center shrink-0">
          <svg viewBox="0 0 280 128" class="w-full h-full" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="Logo Mecánica Plástica">
            <defs>
              <linearGradient id="mpGreenGrad" x1="0%" y1="0%" x2="100%" y2="100%">
                <stop offset="0%" stop-color="#0b6b3a"/><stop offset="100%" stop-color="#074d29"/>
              </linearGradient>
              <linearGradient id="gearGrayGrad" x1="0%" y1="0%" x2="100%" y2="100%">
                <stop offset="0%" stop-color="#a3a8ad"/><stop offset="100%" stop-color="#767b80"/>
              </linearGradient>
            </defs>
            <g transform="translate(62, 64)">
              <rect x="-41" y="-41" width="82" height="82" rx="14" ry="14" transform="rotate(45)" fill="url(#mpGreenGrad)"/>
              <circle cx="34" cy="-2" r="24" fill="#ffffff"/>
              <path d="M -29 22 L -29 -6 C -29 -16 -22 -21 -14 -21 C -8 -21 -4 -18 -2 -14 C 0 -18 5 -21 11 -21 C 19 -21 24 -16 24 -6 L 24 22 L 15 22 L 15 -5 C 15 -10 12 -13 8 -13 C 4 -13 2 -10 2 -5 L 2 22 L -7 22 L -7 -5 C -7 -10 -10 -13 -14 -13 C -18 -13 -20 -10 -20 -5 L -20 22 Z" fill="#ffffff"/>
              <g transform="translate(34, -2)">
                <g fill="url(#gearGrayGrad)" stroke="#4b5563" stroke-width="0.7">
                  <rect x="-2.2" y="-19.5" width="4.4" height="5" rx="0.8"/>
                  <rect x="-2.2" y="-19.5" width="4.4" height="5" rx="0.8" transform="rotate(30)"/>
                  <rect x="-2.2" y="-19.5" width="4.4" height="5" rx="0.8" transform="rotate(60)"/>
                  <rect x="-2.2" y="-19.5" width="4.4" height="5" rx="0.8" transform="rotate(90)"/>
                  <rect x="-2.2" y="-19.5" width="4.4" height="5" rx="0.8" transform="rotate(120)"/>
                  <rect x="-2.2" y="-19.5" width="4.4" height="5" rx="0.8" transform="rotate(150)"/>
                  <rect x="-2.2" y="-19.5" width="4.4" height="5" rx="0.8" transform="rotate(180)"/>
                  <rect x="-2.2" y="-19.5" width="4.4" height="5" rx="0.8" transform="rotate(210)"/>
                  <rect x="-2.2" y="-19.5" width="4.4" height="5" rx="0.8" transform="rotate(240)"/>
                  <rect x="-2.2" y="-19.5" width="4.4" height="5" rx="0.8" transform="rotate(270)"/>
                  <rect x="-2.2" y="-19.5" width="4.4" height="5" rx="0.8" transform="rotate(300)"/>
                  <rect x="-2.2" y="-19.5" width="4.4" height="5" rx="0.8" transform="rotate(330)"/>
                  <circle cx="0" cy="0" r="15.2"/>
                </g>
                <circle cx="0" cy="0" r="7.5" fill="#ffffff" stroke="#4b5563" stroke-width="0.8"/>
              </g>
            </g>
            <text x="128" y="54" font-family="Impact, Arial Narrow, sans-serif" font-size="37" font-weight="700" fill="#4b4f54" transform="scale(0.86, 1.08)">mecanica</text>
            <text x="128" y="88" font-family="Impact, Arial Narrow, sans-serif" font-size="37" font-weight="700" fill="#0d7a36" transform="scale(0.86, 1.08)">plastica</text>
            <rect x="110.5" y="92" width="5.4" height="22" fill="#0d7a36"/>
            <text x="120" y="112" font-family="Arial Narrow, Arial, sans-serif" font-size="13.5" font-weight="700" fill="#111827">PLASTICOS TECNICOS</text>
          </svg>
        </div>
        <div class="flex-1 py-1 px-2 flex flex-col items-center justify-center text-center">
          <div class="font-bold text-[14px] tracking-wide uppercase mb-0.5">MECANICA PLASTICA LIMITADA</div>
          <div class="text-[11px]">Avda. Vicuña Mackenna Nº 1509 - 1511</div>
          <div class="text-[11px]">Santiago</div>
          <div class="text-[11px]">Fono: 223464400</div>
          <div class="text-[11px]">Rut : 83.048.600-3</div>
        </div>
        <div class="w-[180px] flex flex-col justify-center gap-2 shrink-0">
          <div class="flex items-center border border-black bg-[#e5e7eb] h-[26px]">
            <span class="font-bold text-[11px] px-2 whitespace-nowrap">PRES Nº:</span>
            <input type="text" value="{pres_nro}" class="w-full h-full bg-transparent px-1.5 font-semibold text-[11px] outline-none">
          </div>
          <div class="flex items-center border border-black bg-[#e5e7eb] h-[26px]">
            <span class="font-bold text-[11px] px-2 whitespace-nowrap">FSC Nº:</span>
            <input type="text" value="{fsc_nro}" class="w-full h-full bg-transparent px-1.5 font-semibold text-[11px] outline-none">
          </div>
        </div>
      </section>

      <section class="box-border-thick py-2 px-3.5 mb-2.5">
        <div class="grid grid-cols-12 gap-x-4 text-[11.5px]">
          <div class="col-span-7 space-y-1">
            <div class="flex"><span class="w-[82px] shrink-0">Fecha</span><span class="w-[14px] shrink-0">:</span><span class="flex-1">{fecha_str}</span></div>
            <div class="flex"><span class="w-[82px] shrink-0">Señor (es)</span><span class="w-[14px] shrink-0">:</span><span class="flex-1">{esc(cliente.get("razon_social", ""))}</span></div>
            <div class="flex"><span class="w-[82px] shrink-0">Atención</span><span class="w-[14px] shrink-0">:</span><span class="flex-1">{esc(cliente.get("atencion", ""))}</span></div>
            <div class="flex"><span class="w-[82px] shrink-0">Dirección</span><span class="w-[14px] shrink-0">:</span><span class="flex-1">{esc(cliente.get("direccion", ""))}</span></div>
            <div class="flex"><span class="w-[82px] shrink-0">Comuna</span><span class="w-[14px] shrink-0">:</span><span class="flex-1">{comuna_str or "&nbsp;"}</span></div>
            <div class="flex"><span class="w-[82px] shrink-0">Fono</span><span class="w-[14px] shrink-0">:</span><span class="flex-1">{esc(cliente.get("fono", ""))}</span></div>
          </div>
          <div class="col-span-5 space-y-1">
            <div class="flex"><span class="flex-1">&nbsp;</span></div>
            <div class="flex"><span class="w-[78px] shrink-0">RUT</span><span class="w-[14px] shrink-0">:</span><span class="flex-1">{esc(cliente.get("rut", ""))}</span></div>
            <div class="flex"><span class="w-[78px] shrink-0">Giro</span><span class="w-[14px] shrink-0">:</span><span class="flex-1">{giro_str or "&nbsp;"}</span></div>
            <div class="flex"><span class="w-[78px] shrink-0">Ciudad</span><span class="w-[14px] shrink-0">:</span><span class="flex-1">{ciudad_str or "&nbsp;"}</span></div>
            <div class="flex"><span class="w-[78px] shrink-0">Rep Ventas</span><span class="w-[14px] shrink-0">:</span><span class="flex-1">{rep_ventas_str or "&nbsp;"}</span></div>
            <div class="flex"><span class="flex-1">&nbsp;</span></div>
          </div>
        </div>
      </section>

      <section class="box-border-thick py-1.5 px-3 text-center font-semibold text-[11.5px] mb-2.5 bg-[#f9fafb]">
        Nos es grato cotizar(les) lo siguiente
      </section>

      <section class="box-border-thick flex-1 flex flex-col justify-between mb-3">
        <div class="flex-1 flex flex-col">
          <table class="w-full border-collapse text-[11.5px] flex-1">
            <thead>
              <tr class="border-bottom-thick bg-[#f3f4f6] font-bold">
                <th class="w-[12%] py-1.5 px-2 text-center border-right-thick">Cantidad</th>
                <th class="w-[56%] py-1.5 px-3 text-center border-right-thick">Descripción</th>
                <th class="w-[16%] py-1.5 px-2.5 text-center border-right-thick">Valor Unit</th>
                <th class="w-[16%] py-1.5 px-2.5 text-center">Total</th>
              </tr>
            </thead>
            <tbody class="align-top">{cuerpo_tabla}</tbody>
          </table>
        </div>
        <div class="border-top-thick flex justify-end">
          <div class="w-[32%] border-left-thick">
            <div class="flex border-b border-black">
              <div class="w-1/2 py-1 px-2.5 font-bold border-right-thick bg-[#f9fafb]">NETO :</div>
              <div class="w-1/2 py-1 px-2.5 text-right font-semibold tabular-nums">{_fmt_clp(total_neto)}</div>
            </div>
            <div class="flex border-b border-black">
              <div class="w-1/2 py-1 px-2.5 font-bold border-right-thick bg-[#f9fafb]">IVA :</div>
              <div class="w-1/2 py-1 px-2.5 text-right font-semibold tabular-nums">{_fmt_clp(total_iva)}</div>
            </div>
            <div class="flex">
              <div class="w-1/2 py-1.5 px-2.5 font-bold border-right-thick bg-[#f3f4f6]">TOTAL :</div>
              <div class="w-1/2 py-1.5 px-2.5 text-right font-bold tabular-nums bg-[#f3f4f6]">{_fmt_clp(total_final)}</div>
            </div>
          </div>
        </div>
        <div class="border-top-thick px-3 py-2 min-h-[68px]">
          <div class="text-[11.5px] font-medium">{obs_str}</div>
        </div>
      </section>

      <footer class="flex flex-col items-start gap-1.5">
        <div class="w-[330px] box-border-thick flex flex-col">
          <div class="px-3.5 py-2.5 space-y-2 text-[11px]">
            <div class="flex items-baseline"><span class="w-[54px] shrink-0">Nombre</span><span class="w-[10px] shrink-0">:</span><span class="flex-1 overflow-hidden whitespace-nowrap">..................................................</span></div>
            <div class="flex items-baseline"><span class="w-[54px] shrink-0">RUT</span><span class="w-[10px] shrink-0">:</span><span class="flex-1 overflow-hidden whitespace-nowrap">..................................................</span></div>
            <div class="flex items-baseline"><span class="w-[54px] shrink-0">Fecha</span><span class="w-[10px] shrink-0">:</span><span class="flex-1 overflow-hidden whitespace-nowrap">..................................................</span></div>
            <div class="flex items-baseline pt-1"><span class="w-[54px] shrink-0">Firma</span><span class="w-[10px] shrink-0">:</span><span class="flex-1 overflow-hidden whitespace-nowrap">..................................................</span></div>
          </div>
          <div class="bg-black text-white text-center font-bold text-[10.5px] py-1 tracking-wider uppercase border-top-thick">APROBACION DEL CLIENTE</div>
        </div>
        <div class="text-[10.5px] font-semibold text-black">Vendedor: {vendedor_str or "&nbsp;"}</div>
      </footer>
    </article>
  </main>

  <script>
    function copyHtmlCode() {{
      try {{
        const fullHtml = '<!DOCTYPE html>\\n' + document.documentElement.outerHTML;
        const tempTextarea = document.createElement('textarea');
        tempTextarea.value = fullHtml;
        tempTextarea.style.position = 'fixed';
        tempTextarea.style.left = '-9999px';
        document.body.appendChild(tempTextarea);
        tempTextarea.select();
        document.execCommand('copy');
        document.body.removeChild(tempTextarea);
        const feedback = document.getElementById('copyFeedback');
        if (feedback) {{
          feedback.classList.remove('hidden');
          setTimeout(() => feedback.classList.add('hidden'), 2500);
        }}
      }} catch (err) {{
        console.error('Error al copiar HTML:', err);
      }}
    }}
  </script>
</body>
</html>
"""


def _render_tabla_historial_cliente(cliente_rut: str, prefijo_key: str):
    """Muestra las cotizaciones guardadas para `cliente_rut`, permite marcar venta y descargar PDF/HTML."""
    cotizaciones = obtener_presupuestos_por_cliente(cliente_rut)
    if not cotizaciones:
        st.caption("Aún no hay cotizaciones guardadas para este RUT.")
        return

    resumen_filas = []
    for c in cotizaciones:
        items_c = c.get("items") or []
        _, nom_u = inferir_usuario_desde_presupuesto(c)
        resumen_filas.append(
            {
                "PRES Nº": c.get("pres_nro"),
                "Venta": _formatear_estado_venta(c.get("venta_concretada")),
                "Usuario": nom_u,
                "Fecha": c.get("fecha_emision", ""),
                "Ítems": len(items_c),
                "Dólar": float(c.get("dolar_observado") or 0.0),
                "Neto (CLP)": float(c.get("total_neto") or 0.0),
                "Total (CLP)": float(c.get("total_final") or 0.0),
                "FSC Nº": c.get("fsc_nro") or "-",
            }
        )

    df_hist = pd.DataFrame(resumen_filas)
    st.dataframe(
        df_hist.style.format(
            {
                "Dólar": "${:,.2f}",
                "Neto (CLP)": "${:,.0f}",
                "Total (CLP)": "${:,.0f}",
            }
        ),
        use_container_width=True,
        hide_index=True,
    )

    mapa_cot = {
        f"PRES Nº {c.get('pres_nro')} [{_formatear_estado_venta(c.get('venta_concretada'))}] — {c.get('fecha_emision')} (${float(c.get('total_final') or 0):,.0f})": c
        for c in cotizaciones
    }
    sel_label = st.selectbox(
        "Seleccionar cotización para confirmar venta o descargar",
        list(mapa_cot.keys()),
        key=f"{prefijo_key}_sel",
    )
    cot_sel = mapa_cot[sel_label]
    pres_nro_sel = int(cot_sel.get("pres_nro"))

    col_v1, col_v2, col_v3, _ = st.columns([1.3, 1.3, 1.2, 2.2])

    if col_v1.button("✅ Venta Realizada", key=f"{prefijo_key}_ok_{pres_nro_sel}", type="primary"):
        if actualizar_estado_venta(pres_nro_sel, True):
            st.toast(f"✅ PRES Nº {pres_nro_sel} marcado como venta realizada.")
            st.rerun()

    if col_v2.button("❌ No Concretada", key=f"{prefijo_key}_no_{pres_nro_sel}"):
        if actualizar_estado_venta(pres_nro_sel, False):
            st.toast(f"❌ PRES Nº {pres_nro_sel} marcado como no concretada.")
            st.rerun()

    if col_v3.button("⏳ Pendiente", key=f"{prefijo_key}_pend_{pres_nro_sel}"):
        if actualizar_estado_venta(pres_nro_sel, None):
            st.toast(f"⏳ PRES Nº {pres_nro_sel} devuelto a pendiente.")
            st.rerun()

    cli_res = supabase.table("clientes").select("*").eq("rut", cliente_rut).limit(1).execute()
    cli_data = cli_res.data[0] if cli_res.data else {"rut": cliente_rut, "razon_social": cliente_rut}

    items_guardados = [
        {
            "Descripción": it.get("descripcion", ""),
            "Cant.": it.get("cantidad", 1),
            "Descuento": it.get("descuento", "0.0%"),
            "Neto (CLP)": it.get("neto_clp", 0.0),
        }
        for it in (cot_sel.get("items") or [])
    ]

    _, nom_guardado = inferir_usuario_desde_presupuesto(cot_sel)
    meta_guardada = {
        "pres_nro": pres_nro_sel,
        "fsc_nro": cot_sel.get("fsc_nro", ""),
        "fecha": str(cot_sel.get("fecha_emision", "")),
        "comuna": cot_sel.get("comuna", ""),
        "giro": cot_sel.get("giro", ""),
        "ciudad": cot_sel.get("ciudad", ""),
        "rep_ventas": cot_sel.get("rep_ventas") or nom_guardado,
        "vendedor": nom_guardado,
        "usuario_nombre": nom_guardado,
        "observaciones": cot_sel.get("observaciones") or "Plazo de entrega por confirmar con la orden de compra",
    }

    col_d1, col_d2 = st.columns(2)
    html_guardado = generar_html_cotizacion(cliente=cli_data, carrito=items_guardados, meta_doc=meta_guardada)
    col_d1.download_button(
        label=f"⬇️ Descargar PRES Nº {pres_nro_sel} (.html)",
        data=html_guardado.encode("utf-8"),
        file_name=f"cotizacion_{cliente_rut}_PRES_{pres_nro_sel}.html",
        mime="text/html",
        key=f"{prefijo_key}_dl_{pres_nro_sel}",
    )

    try:
        pdf_guardado = generar_pdf_cotizacion(cliente=cli_data, carrito=items_guardados, meta_doc=meta_guardada)
        col_d2.download_button(
            label=f"⬇️ Descargar PRES Nº {pres_nro_sel} (.pdf)",
            data=io.BytesIO(pdf_guardado),
            file_name=f"cotizacion_{cliente_rut}_PRES_{pres_nro_sel}.pdf",
            mime="application/pdf",
            key=f"{prefijo_key}_dl_pdf_{pres_nro_sel}",
        )
    except Exception as e:
        col_d2.caption(f"No se pudo generar PDF: {e}")


def _render_login_admin(key_form: str) -> bool:
    if st.session_state.admin_autenticado:
        return True

    with st.form(key_form):
        st.subheader("Ingreso con Credenciales de Administrador")
        usuario_admin = st.text_input("Usuario Administrador", value=ADMIN_USER).strip().upper()
        pass_input = st.text_input("Contraseña de Administrador", type="password")
        if st.form_submit_button("Ingresar"):
            if usuario_admin != ADMIN_USER:
                st.error(f"El usuario administrador es {ADMIN_USER} ({ADMIN_NAME}).")
            elif ADMIN_PASSWORD and pass_input == ADMIN_PASSWORD:
                st.session_state.admin_autenticado = True
                st.session_state.usuario_cotizador = None
                st.success(f"Acceso concedido ({ADMIN_USER} - {ADMIN_NAME}).")
                st.rerun()
            elif not ADMIN_PASSWORD:
                st.error("Configura ADMIN_PASSWORD en las variables de entorno antes de iniciar sesión.")
            else:
                st.error("Contraseña incorrecta.")
    return False


def _render_login_cotizador(key_form: str) -> bool:
    if st.session_state.usuario_cotizador or st.session_state.admin_autenticado:
        return True

    with st.form(key_form):
        st.subheader("Ingreso al Cotizador")
        st.caption("Usuarios autorizados: MR (Mauricio Rossi), JC (Julio Cortes) o GF (Gian-Franco Rossi).")
        usuario_in = st.text_input("Usuario (MR / JC / GF)").strip().upper()
        clave_in = st.text_input("Clave de acceso", type="password")
        if st.form_submit_button("Ingresar al Cotizador"):
            if usuario_in in USUARIOS_COTIZADOR and clave_in == USUARIOS_COTIZADOR[usuario_in]["clave"]:
                st.session_state.usuario_cotizador = usuario_in
                st.success(f"Sesión iniciada como {usuario_in} - {USUARIOS_COTIZADOR[usuario_in]['nombre']}.")
                st.rerun()
            elif usuario_in == ADMIN_USER and ADMIN_PASSWORD and clave_in == ADMIN_PASSWORD:
                st.session_state.admin_autenticado = True
                st.success(f"Sesión iniciada como {ADMIN_USER} - {ADMIN_NAME}.")
                st.rerun()
            else:
                st.error("Usuario o clave incorrectos.")
    return False


# --- 6. GESTIÓN DEL ESTADO (SESSION STATE) ---
if "cliente_actual" not in st.session_state:
    st.session_state.cliente_actual = None
if "cliente_en_bd" not in st.session_state:
    st.session_state.cliente_en_bd = False
if "carrito" not in st.session_state:
    st.session_state.carrito = []
if "admin_autenticado" not in st.session_state:
    st.session_state.admin_autenticado = False
if "usuario_cotizador" not in st.session_state:
    st.session_state.usuario_cotizador = None
if "mostrar_vista_pdf" not in st.session_state:
    st.session_state.mostrar_vista_pdf = False
if "presupuesto_emitido" not in st.session_state:
    st.session_state.presupuesto_emitido = None
if "confirmar_eliminar_pres" not in st.session_state:
    st.session_state.confirmar_eliminar_pres = None
if "ultimo_pdf_bytes" not in st.session_state:
    st.session_state.ultimo_pdf_bytes = None
if "ultimo_pdf_nombre" not in st.session_state:
    st.session_state.ultimo_pdf_nombre = ""
if "ultimo_pdf_url" not in st.session_state:
    st.session_state.ultimo_pdf_url = ""


def cliente_completo(cli):
    campos = ["rut", "razon_social", "atencion", "fono", "direccion", "correo"]
    return all(cli.get(c) and str(cli.get(c)).strip() != "" for c in campos)


def cerrar_sesion_cliente():
    st.session_state.cliente_actual = None
    st.session_state.cliente_en_bd = False
    st.session_state.carrito = []
    st.session_state.mostrar_vista_pdf = False
    st.session_state.presupuesto_emitido = None
    st.session_state.ultimo_pdf_bytes = None
    st.session_state.ultimo_pdf_nombre = ""
    st.session_state.ultimo_pdf_url = ""
    st.rerun()


def cerrar_sesion_usuario():
    st.session_state.admin_autenticado = False
    st.session_state.usuario_cotizador = None
    st.session_state.cliente_actual = None
    st.session_state.cliente_en_bd = False
    st.session_state.carrito = []
    st.session_state.mostrar_vista_pdf = False
    st.session_state.presupuesto_emitido = None
    st.session_state.ultimo_pdf_bytes = None
    st.session_state.ultimo_pdf_nombre = ""
    st.session_state.ultimo_pdf_url = ""
    st.rerun()


def limpiar_texto_filtro(texto: str) -> str:
    return texto.replace(",", " ").strip()


# --- 7. BARRA LATERAL (NAVEGACIÓN) ---
st.sidebar.title("📌 Menú Principal")

if st.session_state.admin_autenticado:
    opciones_menu = ["🧮 Cotizador", "📊 Estadistica", "🔑 Panel Administrador"]
    st.sidebar.caption(f"Rol: **Administrador ({ADMIN_USER} - {ADMIN_NAME})**")
elif st.session_state.usuario_cotizador:
    opciones_menu = ["🧮 Cotizador"]
    u_cod = st.session_state.usuario_cotizador
    st.sidebar.caption(f"Usuario: **{u_cod} - {USUARIOS_COTIZADOR[u_cod]['nombre']}**")
else:
    opciones_menu = ["🧮 Cotizador", "📊 Estadistica", "🔑 Panel Administrador"]

opcion_menu = st.sidebar.radio("Selecciona una opción:", opciones_menu)
dolar = obtener_dolar_observado()
st.sidebar.metric("💵 Dólar Observado (BD)", f"${dolar:,.2f} CLP")

if st.session_state.admin_autenticado or st.session_state.usuario_cotizador:
    st.sidebar.button("🔒 Cerrar Sesión", on_click=cerrar_sesion_usuario)


# =====================================================================
# OPCIÓN 1: COTIZADOR (VENDEDOR MR / JC / GF)
# =====================================================================
if opcion_menu == "🧮 Cotizador":
    st.title("⚙️ Sistema de Cotización y Gestión")

    if not _render_login_cotizador("form_login_cotizador"):
        st.stop()

    if not ESTRUCTURA_MATERIALES:
        st.warning("No se encontraron materiales en la base de datos. Asegúrate de haber ejecutado el script SQL en Supabase.")
        st.stop()

    usuario_cod_activo, usuario_nom_activo = obtener_info_usuario_actual()

    # --- PANTALLA A: BÚSQUEDA / SELECCIÓN DE CLIENTE ---
    if st.session_state.cliente_actual is None:
        st.subheader("🔍 Buscar Cliente")
        busqueda = st.text_input("Ingresa RUT (ej: 12345678-9) o Razón Social")

        col1, _ = st.columns([1, 4])
        if col1.button("Buscar en Base de Datos", type="primary"):
            busqueda_limpia = limpiar_texto_filtro(busqueda)
            if busqueda_limpia:
                res = (
                    supabase.table("clientes")
                    .select("*")
                    .or_(f"rut.eq.{busqueda_limpia},razon_social.ilike.%{busqueda_limpia}%")
                    .execute()
                )

                if res.data:
                    if len(res.data) == 1:
                        st.session_state.cliente_actual = res.data[0]
                        st.session_state.cliente_en_bd = True
                        st.session_state.presupuesto_emitido = None
                        st.rerun()
                    else:
                        st.warning("Se encontraron múltiples clientes. Sé más específico (usa el RUT).")
                        st.dataframe(res.data, use_container_width=True)
                else:
                    st.info("Cliente no encontrado. Puedes ingresarlo a continuación.")
                    es_rut = "-" in busqueda_limpia
                    st.session_state.cliente_actual = {
                        "rut": busqueda_limpia if es_rut else "",
                        "razon_social": busqueda_limpia if not es_rut else "",
                    }
                    st.session_state.cliente_en_bd = False
                    st.rerun()
            else:
                st.error("Ingresa un dato para buscar.")

    # --- PANTALLA B: COMPLETAR DATOS DEL CLIENTE ---
    elif not cliente_completo(st.session_state.cliente_actual):
        st.warning("⚠️ Los datos del cliente están incompletos o es un cliente nuevo. Por favor complétalos.")
        cli = st.session_state.cliente_actual

        with st.form("form_completar_cliente"):
            c1, c2 = st.columns(2)
            rut = c1.text_input("Rut (Sin puntos, con guión)", value=cli.get("rut", ""), disabled=st.session_state.cliente_en_bd)
            razon_social = c2.text_input("Razon social", value=cli.get("razon_social", ""))
            atencion = c1.text_input("Atencion", value=cli.get("atencion", ""))
            fono = c2.text_input("Fono", value=cli.get("fono", ""))
            direccion = c1.text_input("Direccion", value=cli.get("direccion", ""))
            correo = c2.text_input("Correo", value=cli.get("correo", ""))

            if st.form_submit_button("Guardar y Continuar"):
                if all(x.strip() for x in [rut, razon_social, atencion, fono, direccion, correo]):
                    datos_guardar = {
                        "rut": rut.strip(),
                        "razon_social": razon_social.strip(),
                        "atencion": atencion.strip(),
                        "fono": fono.strip(),
                        "direccion": direccion.strip(),
                        "correo": correo.strip(),
                    }

                    if st.session_state.cliente_en_bd:
                        res = supabase.table("clientes").update(datos_guardar).eq("rut", datos_guardar["rut"]).execute()
                    else:
                        res = supabase.table("clientes").insert(datos_guardar).execute()
                        st.session_state.cliente_en_bd = True

                    if res.data:
                        st.session_state.cliente_actual = res.data[0]
                    else:
                        st.session_state.cliente_actual = datos_guardar
                    st.success("Cliente guardado correctamente.")
                    st.rerun()
                else:
                    st.error("Todos los campos son obligatorios.")

        if st.button("Cancelar / Volver"):
            cerrar_sesion_cliente()

    # --- PANTALLA C: COTIZADOR Y CARRITO ---
    else:
        cli = st.session_state.cliente_actual
        st.info(
            f"👤 **Cliente Activo:** {cli['razon_social']} (RUT: {cli['rut']}) - {cli['correo']} | "
            f"**Cotizador:** {usuario_cod_activo} - {usuario_nom_activo}"
        )
        if st.button("Cambiar Cliente"):
            cerrar_sesion_cliente()

        st.markdown("---")
        st.subheader("🧮 Agregar Producto a la Cotización")

        col_m1, col_m2, col_m3 = st.columns(3)

        material_sel = col_m1.selectbox("Material", list(ESTRUCTURA_MATERIALES.keys()))
        formatos_disponibles = ESTRUCTURA_MATERIALES[material_sel]["formatos"]
        formato_sel = col_m2.selectbox("Formato / Aditivo", formatos_disponibles)
        tipo_venta = col_m3.radio("Tipo de Venta", ["Dimensionado (Trozo)", "Completo (Barra/Plancha entera)"])

        precio_base_usd = float(PRECIOS_BASE_DB.get((material_sel, formato_sel), 12.0))

        res_desc = (
            supabase.table("descuentos_cliente")
            .select("*")
            .eq("cliente_rut", cli["rut"])
            .eq("material", material_sel)
            .eq("tipo_formato", formato_sel)
            .execute()
        )

        descuento_guardado = float(res_desc.data[0]["descuento_porcentaje"]) if res_desc.data else 0.0
        desc_id_guardado = res_desc.data[0]["id"] if res_desc.data else None

        col_desc, col_cant = st.columns([2, 1])

        descuento_aplicado = col_desc.number_input(
            "Descuento a Aplicar (%)",
            value=descuento_guardado,
            min_value=0.0,
            max_value=100.0,
            key=f"desc_{cli['rut']}_{material_sel}_{formato_sel}",
        )

        cantidad_item = col_cant.number_input(
            "Cantidad",
            value=1,
            min_value=1,
            step=1,
            key=f"cant_{cli['rut']}_{material_sel}_{formato_sel}",
        )

        densidad = ESTRUCTURA_MATERIALES[material_sel]["densidad"]
        precio_kilo_usd = precio_base_usd * (1 - descuento_aplicado / 100.0)
        precio_kilo_clp = precio_kilo_usd * dolar
        factor_corte = 1.20 if tipo_venta == "Dimensionado (Trozo)" else 1.00

        txt_precio_usd = (
            f"Precio kg (c/dscto): ${precio_kilo_usd:,.2f} USD/kg"
            if descuento_aplicado > 0
            else f"Precio kg: ${precio_kilo_usd:,.2f} USD/kg"
        )

        subtotal_unitario_neto = 0.0
        kg_unitario_item = 0.0
        medidas_item = ""
        esp_diam_item = ""
        descripcion_item = ""

        st.write("### 📐 Dimensiones")
        c1, c2, c3 = st.columns(3)

        es_barra = "BARRA" in formato_sel.upper()

        if es_barra:
            diametro_mm = c1.number_input("Diámetro (mm)", min_value=5.0, value=60.0)
            largo_cm = c2.number_input(
                "Largo Requerido (cm)",
                min_value=1.0,
                value=100.0 if tipo_venta == "Completo (Barra/Plancha entera)" else 20.0,
            )

            kg_metro = ((diametro_mm * 1.035) ** 2) * (math.pi / 4.0) * densidad * 1000.0 / 1000000.0
            kg_unitario_item = kg_metro * (largo_cm / 100.0)
            valor_cm_lineal = ((kg_metro * precio_kilo_clp) / 100.0) * factor_corte
            subtotal_unitario_neto = valor_cm_lineal * largo_cm
            esp_diam_item = f"Ø{diametro_mm}mm"
            medidas_item = f"{esp_diam_item} x {largo_cm}cm"
            descripcion_item = f"{material_sel} {formato_sel} {medidas_item} ({tipo_venta})"
            st.caption(
                f"Peso est. metro: {kg_metro:.2f} kg | Peso unit.: {kg_unitario_item:.2f} kg | "
                f"Valor cm lineal: ${valor_cm_lineal:.1f} | Unitario neto: ${subtotal_unitario_neto:,.0f} | "
                f"{txt_precio_usd}"
            )

        else:
            espesor_mm = c1.number_input("Espesor (mm)", min_value=1.0, value=20.0)
            ancho_cm = c2.number_input(
                "Ancho Requerido (cm)",
                min_value=1.0,
                value=100.0 if tipo_venta == "Completo (Barra/Plancha entera)" else 30.0,
            )
            largo_cm = c3.number_input(
                "Largo Requerido (cm)",
                min_value=1.0,
                value=300.0 if tipo_venta == "Completo (Barra/Plancha entera)" else 50.0,
            )

            kg_plancha_entera = (espesor_mm * 1.035) * 1000.0 * 3000.0 * densidad / 1000000.0
            kg_unitario_item = (espesor_mm * 1.035) * (ancho_cm * 10.0) * (largo_cm * 10.0) * densidad / 1000000.0
            precio_cm2 = ((kg_plancha_entera * precio_kilo_clp) / (100.0 * 300.0)) * factor_corte
            area_cm2 = ancho_cm * largo_cm
            subtotal_unitario_neto = precio_cm2 * area_cm2
            esp_diam_item = f"{espesor_mm}mm"
            medidas_item = f"{esp_diam_item} [{ancho_cm}cm x {largo_cm}cm]"
            descripcion_item = f"{material_sel} {formato_sel} {medidas_item} ({tipo_venta})"
            st.caption(
                f"Área cotizada: {area_cm2:,.0f} cm² | Peso unit.: {kg_unitario_item:.2f} kg | "
                f"Valor cm²: ${precio_cm2:.2f} | Unitario neto: ${subtotal_unitario_neto:,.0f} | "
                f"{txt_precio_usd}"
            )

        cant_int = int(cantidad_item)
        kg_totales_item = round(kg_unitario_item * cant_int, 3)
        subtotal_neto = subtotal_unitario_neto * cant_int
        color_variante_item = extraer_color_variante(formato_sel, descripcion_item)

        if st.button("➕ Agregar al Carrito de Cotización", type="primary"):
            if descuento_aplicado != descuento_guardado:
                datos_desc = {
                    "cliente_rut": cli["rut"],
                    "material": material_sel,
                    "tipo_formato": formato_sel,
                    "descuento_porcentaje": descuento_aplicado,
                }
                if desc_id_guardado:
                    supabase.table("descuentos_cliente").update(datos_desc).eq("id", desc_id_guardado).execute()
                else:
                    supabase.table("descuentos_cliente").insert(datos_desc).execute()
                st.toast(f"✅ Descuento de {descuento_aplicado}% guardado para {material_sel} {formato_sel}")

            st.session_state.carrito.append(
                {
                    "Descripción": descripcion_item,
                    "Material": material_sel,
                    "Formato": formato_sel,
                    "Color / Variante": color_variante_item,
                    "Espesor / Diámetro": esp_diam_item,
                    "Medidas": medidas_item,
                    "Cant.": cant_int,
                    "Kg Unit.": round(kg_unitario_item, 3),
                    "Kg Totales": kg_totales_item,
                    "Descuento": f"{descuento_aplicado}%",
                    "Neto (CLP)": subtotal_neto,
                    "IVA (CLP)": subtotal_neto * 0.19,
                    "Total (CLP)": subtotal_neto * 1.19,
                }
            )
            st.session_state.presupuesto_emitido = None
            st.rerun()

        # --- RESUMEN DE CARRITO ---
        st.markdown("---")
        st.subheader("🛒 Resumen de Cotización Actual")

        if len(st.session_state.carrito) > 0:
            df_carrito = pd.DataFrame(st.session_state.carrito)

            st.dataframe(
                df_carrito.style.format(
                    {
                        "Kg Unit.": "{:,.2f} kg",
                        "Kg Totales": "{:,.2f} kg",
                        "Neto (CLP)": "${:,.0f}",
                        "IVA (CLP)": "${:,.0f}",
                        "Total (CLP)": "${:,.0f}",
                    }
                ),
                use_container_width=True,
            )

            total_neto = sum(item["Neto (CLP)"] for item in st.session_state.carrito)
            total_iva = total_neto * 0.19
            total_final = total_neto + total_iva
            total_kg_carrito = sum(float(item.get("Kg Totales", 0.0) or 0.0) for item in st.session_state.carrito)

            st.success(
                f"### Total Cotización: ${total_final:,.0f} CLP (Neto: ${total_neto:,.0f} + IVA) | "
                f"Peso Total: {total_kg_carrito:,.2f} kg"
            )

            st.markdown("#### 📋 Datos Adicionales del Documento y Envío")
            m1, m2, m3 = st.columns(3)
            fsc_nro = m1.text_input("FSC Nº", value="")
            fecha_doc = m2.text_input("Fecha", value=datetime.now().strftime("%d-%m-%Y"))
            comuna_doc = m3.text_input("Comuna", value="")

            m4, m5, m6 = st.columns(3)
            giro_doc = m4.text_input("Giro", value="")
            ciudad_doc = m5.text_input("Ciudad", value="Santiago")
            rep_ventas_doc = m6.text_input("Rep Ventas", value=usuario_nom_activo)

            obs_doc = st.text_input(
                "Observaciones",
                value="Plazo de entrega por confirmar con la orden de compra",
            )

            c_env1, c_env2 = st.columns(2)
            enviar_email_chk = c_env1.checkbox(
                f"Enviar PDF por Correo a {cli.get('correo', '')}",
                value=True,
            )
            enviar_wa_chk = c_env2.checkbox(
                f"Enviar PDF por WhatsApp a {cli.get('fono', '')}",
                value=False,
            )

            col_b1, col_b2, _ = st.columns([1.2, 2.2, 2.6])
            if col_b1.button("🗑️ Vaciar Carrito"):
                st.session_state.carrito = []
                st.session_state.mostrar_vista_pdf = False
                st.session_state.presupuesto_emitido = None
                st.session_state.ultimo_pdf_bytes = None
                st.session_state.ultimo_pdf_nombre = ""
                st.session_state.ultimo_pdf_url = ""
                st.rerun()

            if col_b2.button("💾📄 Emitir y Guardar Cotización (PRES Nº)", type="primary"):
                meta_guardar = {
                    "fsc_nro": fsc_nro,
                    "comuna": comuna_doc,
                    "giro": giro_doc,
                    "ciudad": ciudad_doc,
                    "rep_ventas": rep_ventas_doc or usuario_nom_activo,
                    "observaciones": obs_doc,
                    "usuario_codigo": usuario_cod_activo,
                    "usuario_nombre": usuario_nom_activo,
                }
                try:
                    registro = guardar_presupuesto_cliente(
                        cliente_rut=cli["rut"],
                        carrito=st.session_state.carrito,
                        dolar_valor=dolar,
                        meta_doc=meta_guardar,
                    )
                    if registro:
                        pres_nro_val = registro.get("pres_nro")
                        st.session_state.presupuesto_emitido = registro
                        st.session_state.mostrar_vista_pdf = True

                        meta_pdf = {
                            "pres_nro": pres_nro_val,
                            "fsc_nro": fsc_nro,
                            "fecha": fecha_doc,
                            "comuna": comuna_doc,
                            "giro": giro_doc,
                            "ciudad": ciudad_doc,
                            "rep_ventas": rep_ventas_doc or usuario_nom_activo,
                            "vendedor": usuario_nom_activo,
                            "usuario_nombre": usuario_nom_activo,
                            "observaciones": obs_doc,
                        }

                        filename_pdf = f"cotizacion_{cli.get('rut', 'cliente')}_PRES_{pres_nro_val}.pdf"
                        pdf_bytes = generar_pdf_cotizacion(
                            cliente=cli,
                            carrito=st.session_state.carrito,
                            meta_doc=meta_pdf,
                        )
                        st.session_state.ultimo_pdf_bytes = pdf_bytes
                        st.session_state.ultimo_pdf_nombre = filename_pdf

                        st.success(
                            f"✅ Cotización guardada en el RUT **{cli['rut']}** con **PRES Nº {pres_nro_val}** "
                            f"a nombre de **{usuario_nom_activo} ({usuario_cod_activo})**."
                        )

                        pdf_url = ""
                        try:
                            pdf_url = subir_pdf_supabase_storage(pdf_bytes, filename_pdf, bucket="cotizaciones")
                            st.session_state.ultimo_pdf_url = pdf_url
                            st.success(f"☁️ PDF guardado en Supabase Storage: {pdf_url}")
                        except Exception as storage_err:
                            st.warning(f"No se pudo subir el PDF a Supabase Storage: {storage_err}")

                        if enviar_email_chk and cli.get("correo"):
                            ok_mail, msg_mail = enviar_correo_cotizacion_pdf(
                                destinatario=cli["correo"],
                                asunto=f"Cotización PRES Nº {pres_nro_val} - Mecánica Plástica",
                                cuerpo=(
                                    f"Hola {cli.get('atencion') or cli.get('razon_social', '')},\n\n"
                                    f"Adjuntamos la cotización PRES Nº {pres_nro_val} en formato PDF.\n"
                                    + (f"Enlace directo: {pdf_url}\n" if pdf_url else "")
                                    + "\nSaludos cordiales,\nMecánica Plástica Limitada"
                                ),
                                pdf_bytes=pdf_bytes,
                                filename=filename_pdf,
                            )
                            (st.success if ok_mail else st.warning)(f"Correo: {msg_mail}")

                        if enviar_wa_chk and cli.get("fono"):
                            if pdf_url:
                                ok_wa, msg_wa = enviar_whatsapp_documento_pdf(
                                    telefono=cli["fono"],
                                    pdf_url=pdf_url,
                                    filename=filename_pdf,
                                    caption=f"Cotización PRES Nº {pres_nro_val} - {cli.get('razon_social', '')}",
                                )
                                (st.success if ok_wa else st.warning)(f"WhatsApp: {msg_wa}")
                            else:
                                st.warning("WhatsApp omitido porque no se pudo obtener la URL pública del PDF en Supabase Storage.")
                    else:
                        st.error("No se pudo obtener el número correlativo al guardar la cotización.")
                except Exception as e:
                    st.error(f"Error al guardar la cotización en Supabase: {e}")

            if st.session_state.mostrar_vista_pdf and st.session_state.presupuesto_emitido:
                reg = st.session_state.presupuesto_emitido
                meta_doc = {
                    "pres_nro": reg.get("pres_nro", ""),
                    "fsc_nro": fsc_nro,
                    "fecha": fecha_doc,
                    "comuna": comuna_doc,
                    "giro": giro_doc,
                    "ciudad": ciudad_doc,
                    "rep_ventas": rep_ventas_doc or usuario_nom_activo,
                    "vendedor": usuario_nom_activo,
                    "usuario_nombre": usuario_nom_activo,
                    "observaciones": obs_doc,
                }

                tab_pdf, tab_html = st.tabs(["📄 Vista Previa PDF", "🌐 Vista Previa HTML"])

                with tab_pdf:
                    if st.session_state.ultimo_pdf_bytes:
                        if st.session_state.ultimo_pdf_url:
                            st.caption(f"URL en Supabase Storage: {st.session_state.ultimo_pdf_url}")
                        mostrar_visor_y_descarga_pdf(
                            st.session_state.ultimo_pdf_bytes,
                            st.session_state.ultimo_pdf_nombre,
                            key_suffix=str(reg.get("pres_nro", "actual")),
                        )
                    else:
                        st.info("Aún no hay PDF generado en esta sesión.")

                with tab_html:
                    html_cotizacion = generar_html_cotizacion(
                        cliente=cli,
                        carrito=st.session_state.carrito,
                        meta_doc=meta_doc,
                    )
                    nombre_archivo = f"cotizacion_{cli.get('rut', 'cliente')}_PRES_{reg.get('pres_nro')}.html"
                    st.download_button(
                        label="⬇️ Descargar Cotización HTML",
                        data=html_cotizacion.encode("utf-8"),
                        file_name=nombre_archivo,
                        mime="text/html",
                    )
                    components.html(html_cotizacion, height=1080, scrolling=True)
        else:
            st.write("El carrito está vacío.")

        # --- HISTORIAL DE COTIZACIONES DEL CLIENTE ACTIVO ---
        st.markdown("---")
        st.subheader(f"🗂️ Cotizaciones Guardadas — RUT {cli['rut']}")
        _render_tabla_historial_cliente(cli["rut"], prefijo_key="cotizador_hist")


# =====================================================================
# OPCIÓN 2: ESTADÍSTICA DE COTIZACIONES, VENTAS, KILOS Y MEDIDAS
# =====================================================================
elif opcion_menu == "📊 Estadistica":
    st.title("📊 Estadistica de Cotizaciones, Ventas, Kilos y Medidas")

    if _render_login_admin("form_login_estadistica"):
        presupuestos = obtener_todos_los_presupuestos()
        clientes_lista = obtener_clientes_todos()
        mapa_clientes = {c.get("rut", ""): c.get("razon_social", "Sin nombre") for c in clientes_lista}

        if not presupuestos:
            st.info("Aún no hay cotizaciones registradas en la base de datos para mostrar estadísticas.")
        else:
            mapa_usuarios_pres = {}
            opciones_usuario_filtro = {"Todos": None}
            for p in presupuestos:
                u_cod, u_nom = inferir_usuario_desde_presupuesto(p)
                etiqueta_u = f"{u_cod} - {u_nom}" if u_cod not in ("SIN_ASIGNAR", "OTRO") else u_nom
                mapa_usuarios_pres[int(p.get("pres_nro"))] = (u_cod, u_nom, etiqueta_u)
                opciones_usuario_filtro[etiqueta_u] = etiqueta_u

            for cod_base, nom_base in NOMBRES_USUARIOS.items():
                etq = f"{cod_base} - {nom_base}"
                opciones_usuario_filtro.setdefault(etq, etq)

            filas_items = []
            for p in presupuestos:
                rut_p = p.get("cliente_rut", "")
                nombre_p = mapa_clientes.get(rut_p, rut_p)
                estado_txt = _formatear_estado_venta(p.get("venta_concretada"))
                fecha_p = str(p.get("fecha_emision", ""))
                pres_nro_p = int(p.get("pres_nro"))
                _, _, etiqueta_u = mapa_usuarios_pres[pres_nro_p]

                for it in (p.get("items") or []):
                    desc_it = str(it.get("descripcion", ""))
                    mat_it = str(it.get("material", "") or "").strip()
                    if not mat_it:
                        mat_it = "Otro / Sin especificar"
                        for m in DENSIDADES_MATERIALES:
                            if re.search(rf"\b{re.escape(m)}\b", desc_it.upper()):
                                mat_it = m
                                break

                    fmt_it = str(it.get("formato", "") or "").strip() or "General"
                    color_it = str(it.get("color_o_variante", "") or "").strip() or extraer_color_variante(fmt_it, desc_it)
                    medidas_it = str(it.get("medidas", "") or "").strip() or extraer_medidas_desde_descripcion(desc_it)
                    esp_diam_it = str(it.get("espesor_o_diametro", "") or "").strip() or extraer_espesor_o_diametro(
                        medidas_it, desc_it
                    )
                    cant_it = int(float(it.get("cantidad", 1) or 1))
                    kg_it = estimar_kg_desde_item_antiguo({**it, "material": mat_it})
                    neto_it = float(it.get("neto_clp", 0.0) or 0.0)
                    total_it = float(it.get("total_clp", neto_it * 1.19) or 0.0)

                    filas_items.append(
                        {
                            "PRES Nº": pres_nro_p,
                            "Fecha": fecha_p,
                            "Usuario": etiqueta_u,
                            "RUT": rut_p,
                            "Cliente": nombre_p,
                            "Venta": estado_txt,
                            "Material": mat_it,
                            "Formato": fmt_it,
                            "Color / Variante": color_it,
                            "Espesor / Diámetro": esp_diam_it,
                            "Medidas": medidas_it,
                            "Cantidad": cant_it,
                            "Kilos": kg_it,
                            "Neto (CLP)": neto_it,
                            "Total (CLP)": total_it,
                        }
                    )

            df_items_all = pd.DataFrame(filas_items)

            # --- ANALÍTICA POR USUARIO (GLOBAL) ---
            st.subheader("👤 Analítica por Usuario")
            filas_user = []
            for p in presupuestos:
                pres_nro_p = int(p.get("pres_nro"))
                _, _, etiqueta_u = mapa_usuarios_pres[pres_nro_p]
                total_p = float(p.get("total_final") or 0.0)
                estado_p = p.get("venta_concretada")
                kg_p = sum(
                    estimar_kg_desde_item_antiguo(it)
                    for it in (p.get("items") or [])
                )
                filas_user.append(
                    {
                        "Usuario": etiqueta_u,
                        "Cotizaciones": 1,
                        "Ventas (✅)": 1 if estado_p is True else 0,
                        "Rechazadas (❌)": 1 if estado_p is False else 0,
                        "Pendientes (⏳)": 1 if estado_p is None else 0,
                        "Kilos": kg_p,
                        "Total Cotizado (CLP)": total_p,
                        "Total Vendido (CLP)": total_p if estado_p is True else 0.0,
                    }
                )

            df_user_stats = (
                pd.DataFrame(filas_user)
                .groupby("Usuario", as_index=False)
                .sum(numeric_only=True)
                .sort_values("Total Cotizado (CLP)", ascending=False)
            )
            df_user_stats["Tasa Cierre (%)"] = df_user_stats.apply(
                lambda r: (r["Ventas (✅)"] / (r["Ventas (✅)"] + r["Rechazadas (❌)"]) * 100.0)
                if (r["Ventas (✅)"] + r["Rechazadas (❌)"]) > 0
                else 0.0,
                axis=1,
            )

            col_u1, col_u2 = st.columns([1.2, 1.8])
            with col_u1:
                st.bar_chart(df_user_stats.set_index("Usuario")["Total Cotizado (CLP)"])
            with col_u2:
                st.dataframe(
                    df_user_stats.style.format(
                        {
                            "Kilos": "{:,.2f} kg",
                            "Total Cotizado (CLP)": "${:,.0f}",
                            "Total Vendido (CLP)": "${:,.0f}",
                            "Tasa Cierre (%)": "{:.1f}%",
                        }
                    ),
                    use_container_width=True,
                    hide_index=True,
                )

            st.markdown("---")
            col_f1, col_f2, col_f3, col_f4, col_f5, col_f6 = st.columns(6)
            filtro_usuario = col_f1.selectbox("Usuario", list(opciones_usuario_filtro.keys()))
            filtro_estado = col_f2.selectbox(
                "Estado de Venta",
                ["Todos", "✅ Sí", "❌ No", "⏳ Pendiente"],
            )
            opciones_mat_stats = ["Todos"] + (
                sorted(df_items_all["Material"].unique().tolist()) if not df_items_all.empty else []
            )
            filtro_mat_stats = col_f3.selectbox("Material", opciones_mat_stats)

            df_fmt_base = (
                df_items_all if filtro_mat_stats == "Todos" else df_items_all[df_items_all["Material"] == filtro_mat_stats]
            )
            opciones_fmt_stats = ["Todos"] + (
                sorted(df_fmt_base["Formato"].unique().tolist()) if not df_fmt_base.empty else []
            )
            filtro_fmt_stats = col_f4.selectbox("Formato", opciones_fmt_stats)

            df_dim_base = (
                df_fmt_base if filtro_fmt_stats == "Todos" else df_fmt_base[df_fmt_base["Formato"] == filtro_fmt_stats]
            )
            opciones_color_stats = ["Todos"] + (
                sorted(df_dim_base["Color / Variante"].unique().tolist()) if not df_dim_base.empty else []
            )
            filtro_color_stats = col_f5.selectbox("Color / Variante", opciones_color_stats)

            fmt_upper = filtro_fmt_stats.upper()
            if "BARRA" in fmt_upper:
                label_dim = "Diámetro"
            elif filtro_fmt_stats != "Todos":
                label_dim = "Espesor"
            else:
                label_dim = "Espesor / Diámetro"

            opciones_esp_diam = ["Todos"] + (
                sorted(df_dim_base["Espesor / Diámetro"].unique().tolist()) if not df_dim_base.empty else []
            )
            filtro_esp_diam = col_f6.selectbox(label_dim, opciones_esp_diam)

            filtro_cliente = st.text_input("Filtrar por RUT o Razón Social", value="")

            df_items_filt = df_items_all.copy()
            if not df_items_filt.empty:
                if filtro_usuario != "Todos":
                    df_items_filt = df_items_filt[df_items_filt["Usuario"] == filtro_usuario]
                if filtro_estado != "Todos":
                    df_items_filt = df_items_filt[df_items_filt["Venta"] == filtro_estado]
                if filtro_mat_stats != "Todos":
                    df_items_filt = df_items_filt[df_items_filt["Material"] == filtro_mat_stats]
                if filtro_fmt_stats != "Todos":
                    df_items_filt = df_items_filt[df_items_filt["Formato"] == filtro_fmt_stats]
                if filtro_color_stats != "Todos":
                    df_items_filt = df_items_filt[df_items_filt["Color / Variante"] == filtro_color_stats]
                if filtro_esp_diam != "Todos":
                    df_items_filt = df_items_filt[df_items_filt["Espesor / Diámetro"] == filtro_esp_diam]
                if filtro_cliente.strip():
                    q = filtro_cliente.strip().lower()
                    df_items_filt = df_items_filt[
                        df_items_filt["RUT"].str.lower().str.contains(q, na=False)
                        | df_items_filt["Cliente"].str.lower().str.contains(q, na=False)
                    ]

            presupuestos_filtrados = []
            for p in presupuestos:
                pres_nro_p = int(p.get("pres_nro"))
                _, _, etiqueta_u = mapa_usuarios_pres[pres_nro_p]
                rut_p = p.get("cliente_rut", "")
                nombre_p = mapa_clientes.get(rut_p, rut_p)
                estado_txt = _formatear_estado_venta(p.get("venta_concretada"))
                if filtro_usuario != "Todos" and etiqueta_u != filtro_usuario:
                    continue
                if filtro_estado != "Todos" and estado_txt != filtro_estado:
                    continue
                if filtro_cliente.strip():
                    q = filtro_cliente.strip().lower()
                    if q not in rut_p.lower() and q not in nombre_p.lower():
                        continue
                presupuestos_filtrados.append(p)

            total_kg_global = float(df_items_filt["Kilos"].sum()) if not df_items_filt.empty else 0.0
            kg_vendidos_global = (
                float(df_items_filt[df_items_filt["Venta"] == "✅ Sí"]["Kilos"].sum())
                if not df_items_filt.empty
                else 0.0
            )

            total_cotizado = sum(float(p.get("total_final") or 0.0) for p in presupuestos_filtrados)
            ventas_ok = [p for p in presupuestos_filtrados if p.get("venta_concretada") is True]
            ventas_no = [p for p in presupuestos_filtrados if p.get("venta_concretada") is False]
            ventas_pend = [p for p in presupuestos_filtrados if p.get("venta_concretada") is None]

            monto_vendido = sum(float(p.get("total_final") or 0.0) for p in ventas_ok)
            monto_no_concretado = sum(float(p.get("total_final") or 0.0) for p in ventas_no)
            monto_pendiente = sum(float(p.get("total_final") or 0.0) for p in ventas_pend)

            cerradas_total = len(ventas_ok) + len(ventas_no)
            tasa_cierre = (len(ventas_ok) / cerradas_total * 100.0) if cerradas_total > 0 else 0.0

            k1, k2, k3, k4, k5 = st.columns(5)
            k1.metric("Total Cotizado", f"${total_cotizado:,.0f}", f"{len(presupuestos_filtrados)} cotizaciones")
            k2.metric("Ventas Concretadas (✅)", f"${monto_vendido:,.0f}", f"{len(ventas_ok)} ventas")
            k3.metric("Canceladas (❌) / Pend. (⏳)", f"${monto_no_concretado:,.0f}", f"Pend: ${monto_pendiente:,.0f}")
            k4.metric("Total Kilos Cotizados", f"{total_kg_global:,.2f} kg", f"Vendidos: {kg_vendidos_global:,.2f} kg")
            k5.metric("Tasa de Cierre", f"{tasa_cierre:.1f}%", f"{len(ventas_ok)}/{cerradas_total} cerradas")

            if df_items_filt.empty:
                st.warning("No hay registros que coincidan con los filtros seleccionados.")
            else:
                st.subheader("⚖️ Kilos Cotizados por Material y Formato")
                df_mat_fmt = (
                    df_items_filt.groupby(["Material", "Formato"], as_index=False)
                    .agg(
                        Unidades=("Cantidad", "sum"),
                        Kilos=("Kilos", "sum"),
                        Neto_CLP=("Neto (CLP)", "sum"),
                        Total_CLP=("Total (CLP)", "sum"),
                    )
                    .sort_values("Kilos", ascending=False)
                )
                df_mat_fmt["Material - Formato"] = df_mat_fmt["Material"] + " | " + df_mat_fmt["Formato"]

                col_g1, col_g2 = st.columns([1.3, 1.7])
                with col_g1:
                    st.bar_chart(df_mat_fmt.set_index("Material - Formato")["Kilos"])
                with col_g2:
                    st.dataframe(
                        df_mat_fmt[["Material", "Formato", "Unidades", "Kilos", "Neto_CLP", "Total_CLP"]].rename(
                            columns={"Neto_CLP": "Neto (CLP)", "Total_CLP": "Total (CLP)"}
                        ).style.format(
                            {
                                "Kilos": "{:,.2f} kg",
                                "Neto (CLP)": "${:,.0f}",
                                "Total (CLP)": "${:,.0f}",
                            }
                        ),
                        use_container_width=True,
                        hide_index=True,
                    )

                st.markdown("---")
                st.subheader("🎨 Estadística por Material, Colores / Variantes, Espesor / Diámetro y Medidas")
                t_mat, t_col, t_esp, t_med = st.tabs(
                    ["🧪 Por Material", "🎨 Por Color / Variante", "📐 Por Espesor / Diámetro", "📏 Por Medidas Completas"]
                )

                with t_mat:
                    df_por_mat = (
                        df_items_filt.groupby("Material", as_index=False)
                        .agg(
                            Unidades=("Cantidad", "sum"),
                            Kilos=("Kilos", "sum"),
                            Total_CLP=("Total (CLP)", "sum"),
                        )
                        .sort_values("Kilos", ascending=False)
                    )
                    st.dataframe(
                        df_por_mat.style.format({"Kilos": "{:,.2f} kg", "Total_CLP": "${:,.0f}"}),
                        use_container_width=True,
                        hide_index=True,
                    )

                with t_col:
                    df_por_col = (
                        df_items_filt.groupby(["Material", "Color / Variante"], as_index=False)
                        .agg(
                            Unidades=("Cantidad", "sum"),
                            Kilos=("Kilos", "sum"),
                            Total_CLP=("Total (CLP)", "sum"),
                        )
                        .sort_values("Kilos", ascending=False)
                    )
                    st.dataframe(
                        df_por_col.style.format({"Kilos": "{:,.2f} kg", "Total_CLP": "${:,.0f}"}),
                        use_container_width=True,
                        hide_index=True,
                    )

                with t_esp:
                    df_por_esp = (
                        df_items_filt.groupby(["Material", "Formato", "Espesor / Diámetro"], as_index=False)
                        .agg(
                            Veces_Cotizada=("PRES Nº", "count"),
                            Unidades=("Cantidad", "sum"),
                            Kilos=("Kilos", "sum"),
                            Total_CLP=("Total (CLP)", "sum"),
                        )
                        .sort_values("Kilos", ascending=False)
                    )
                    st.dataframe(
                        df_por_esp.style.format({"Kilos": "{:,.2f} kg", "Total_CLP": "${:,.0f}"}),
                        use_container_width=True,
                        hide_index=True,
                    )

                with t_med:
                    df_por_med = (
                        df_items_filt.groupby(["Material", "Formato", "Medidas"], as_index=False)
                        .agg(
                            Veces_Cotizada=("PRES Nº", "count"),
                            Unidades=("Cantidad", "sum"),
                            Kilos=("Kilos", "sum"),
                            Total_CLP=("Total (CLP)", "sum"),
                        )
                        .sort_values("Unidades", ascending=False)
                    )
                    st.dataframe(
                        df_por_med.style.format({"Kilos": "{:,.2f} kg", "Total_CLP": "${:,.0f}"}),
                        use_container_width=True,
                        hide_index=True,
                    )

                st.markdown("---")
                st.subheader("📋 Detalle de Ítems Cotizados")
                st.dataframe(
                    df_items_filt[
                        [
                            "PRES Nº",
                            "Fecha",
                            "Usuario",
                            "RUT",
                            "Cliente",
                            "Venta",
                            "Material",
                            "Formato",
                            "Color / Variante",
                            "Espesor / Diámetro",
                            "Medidas",
                            "Cantidad",
                            "Kilos",
                            "Total (CLP)",
                        ]
                    ].style.format(
                        {
                            "Kilos": "{:,.2f} kg",
                            "Total (CLP)": "${:,.0f}",
                        }
                    ),
                    use_container_width=True,
                    hide_index=True,
                )

            if presupuestos_filtrados:
                st.markdown("---")
                st.markdown("#### 🎯 Estado de Venta por Cotización (✓ Aceptar / ✕ Rechazar / 🗑️ Eliminar)")
                st.caption("Cada cotización tiene sus acciones al costado. Al eliminarla se borra de Supabase y de todas las estadísticas.")

                with st.container(height=420):
                    for p in presupuestos_filtrados:
                        pres_nro_stats = int(p.get("pres_nro"))
                        _, _, etiqueta_u = mapa_usuarios_pres[pres_nro_stats]
                        rut_p = p.get("cliente_rut", "")
                        nombre_p = mapa_clientes.get(rut_p, rut_p)
                        estado_actual = p.get("venta_concretada")
                        estado_txt = _formatear_estado_venta(estado_actual)
                        fecha_p = p.get("fecha_emision", "")
                        total_p = float(p.get("total_final") or 0.0)

                        col_info, col_ok, col_no, col_pend, col_del = st.columns([4.9, 0.7, 0.7, 0.7, 0.7])
                        col_info.markdown(
                            f"**PRES Nº {pres_nro_stats}** · {estado_txt} · **{etiqueta_u}** · {nombre_p} ({rut_p}) · "
                            f"{fecha_p} · **${total_p:,.0f}**"
                        )

                        if col_ok.button(
                            "✓",
                            key=f"stats_row_ok_{pres_nro_stats}",
                            help="Aceptar venta",
                            type="primary" if estado_actual is True else "secondary",
                            use_container_width=True,
                        ):
                            if actualizar_estado_venta(pres_nro_stats, True):
                                st.toast(f"✅ PRES Nº {pres_nro_stats} confirmado como venta realizada.")
                                st.rerun()

                        if col_no.button(
                            "✕",
                            key=f"stats_row_no_{pres_nro_stats}",
                            help="Rechazar / cancelar venta",
                            type="primary" if estado_actual is False else "secondary",
                            use_container_width=True,
                        ):
                            if actualizar_estado_venta(pres_nro_stats, False):
                                st.toast(f"❌ PRES Nº {pres_nro_stats} marcado como rechazado.")
                                st.rerun()

                        if col_pend.button(
                            "⏳",
                            key=f"stats_row_pend_{pres_nro_stats}",
                            help="Dejar pendiente",
                            use_container_width=True,
                        ):
                            if actualizar_estado_venta(pres_nro_stats, None):
                                st.toast(f"⏳ PRES Nº {pres_nro_stats} dejado como pendiente.")
                                st.rerun()

                        if col_del.button(
                            "🗑️",
                            key=f"stats_row_del_{pres_nro_stats}",
                            help="Eliminar cotización definitivamente",
                            use_container_width=True,
                        ):
                            st.session_state.confirmar_eliminar_pres = pres_nro_stats
                            st.rerun()

                        if st.session_state.confirmar_eliminar_pres == pres_nro_stats:
                            c_warn, c_si, c_cancel = st.columns([5.6, 1.05, 1.05])
                            c_warn.warning(
                                f"¿Eliminar definitivamente **PRES Nº {pres_nro_stats}**? Esta acción no se puede deshacer."
                            )
                            if c_si.button(
                                "Sí, eliminar",
                                key=f"stats_confirm_del_{pres_nro_stats}",
                                type="primary",
                                use_container_width=True,
                            ):
                                if eliminar_presupuesto(pres_nro_stats):
                                    st.session_state.confirmar_eliminar_pres = None
                                    st.toast(f"🗑️ PRES Nº {pres_nro_stats} eliminado completamente.")
                                    st.rerun()
                            if c_cancel.button(
                                "Cancelar",
                                key=f"stats_cancel_del_{pres_nro_stats}",
                                use_container_width=True,
                            ):
                                st.session_state.confirmar_eliminar_pres = None
                                st.rerun()


# =====================================================================
# OPCIÓN 3: PANEL DE ADMINISTRADOR (EXCLUSIVO GF)
# =====================================================================
elif opcion_menu == "🔑 Panel Administrador":
    st.title("🔑 Panel de Administración y Configuración")

    if _render_login_admin("form_login_admin"):
        tab_clientes, tab_precios, tab_dolar = st.tabs(
            ["👥 Clientes y Descuentos", "🛠️ Precios Base Materiales", "💵 Dólar Observado"]
        )

        # --- TAB 1: GESTIÓN DE CLIENTES Y DESCUENTOS ---
        with tab_clientes:
            st.subheader("👥 Gestión de Clientes y Descuentos por Material / Subcategoría")
            clientes = obtener_clientes_todos()

            if not clientes:
                st.info("No hay clientes registrados en la base de datos.")
            else:
                opciones_clientes = {
                    f"{c.get('razon_social', 'Sin nombre')} — RUT: {c.get('rut', '')}": c
                    for c in clientes
                }
                etiqueta_sel = st.selectbox("Selecciona un Cliente", list(opciones_clientes.keys()))
                cli_sel = opciones_clientes[etiqueta_sel]
                rut_sel = cli_sel["rut"]

                st.markdown("#### 📋 Datos del Cliente")
                with st.form("form_admin_editar_cliente"):
                    c1, c2, c3 = st.columns(3)
                    razon_social_ed = c1.text_input("Razón Social", value=cli_sel.get("razon_social", ""))
                    atencion_ed = c2.text_input("Atención", value=cli_sel.get("atencion", ""))
                    fono_ed = c3.text_input("Fono", value=cli_sel.get("fono", ""))
                    direccion_ed = c1.text_input("Dirección", value=cli_sel.get("direccion", ""))
                    correo_ed = c2.text_input("Correo", value=cli_sel.get("correo", ""))
                    c3.text_input("RUT", value=rut_sel, disabled=True)

                    if st.form_submit_button("💾 Guardar Datos del Cliente"):
                        if all(x.strip() for x in [razon_social_ed, atencion_ed, fono_ed, direccion_ed, correo_ed]):
                            try:
                                supabase.table("clientes").update(
                                    {
                                        "razon_social": razon_social_ed.strip(),
                                        "atencion": atencion_ed.strip(),
                                        "fono": fono_ed.strip(),
                                        "direccion": direccion_ed.strip(),
                                        "correo": correo_ed.strip(),
                                    }
                                ).eq("rut", rut_sel).execute()
                                st.success("✅ Datos del cliente actualizados.")
                                st.rerun()
                            except Exception as e:
                                st.error(f"Error al actualizar cliente: {e}")
                        else:
                            st.error("Completa todos los campos del cliente.")

                st.markdown("---")
                st.markdown(f"#### 🏷️ Descuentos Configurados para **{cli_sel.get('razon_social', rut_sel)}**")
                st.caption(
                    "Visualiza el descuento por material y subcategoría (formato). Edita la columna **Descuento (%)** directamente y guarda."
                )

                df_descuentos_orig = construir_matriz_descuentos_cliente(rut_sel)

                if df_descuentos_orig.empty:
                    st.warning("No hay materiales cargados para mostrar descuentos.")
                else:
                    filtro_mat = st.selectbox(
                        "Filtrar por Material",
                        ["Todos"] + list(ESTRUCTURA_MATERIALES.keys()),
                        key=f"filtro_mat_{rut_sel}",
                    )

                    if filtro_mat == "Todos":
                        df_base_vista = df_descuentos_orig.copy()
                    else:
                        df_base_vista = df_descuentos_orig[
                            df_descuentos_orig["material"] == filtro_mat
                        ].copy()

                    df_base_vista = df_base_vista.reset_index(drop=True)

                    editados_desc = st.data_editor(
                        df_base_vista,
                        disabled=["material", "subcategoria_formato", "precio_base_usd"],
                        column_config={
                            "material": st.column_config.TextColumn("Material"),
                            "subcategoria_formato": st.column_config.TextColumn("Subcategoría / Formato"),
                            "precio_base_usd": st.column_config.NumberColumn(
                                "Precio Base (USD/kg)", format="$%.2f"
                            ),
                            "descuento_porcentaje": st.column_config.NumberColumn(
                                "Descuento (%)",
                                min_value=0.0,
                                max_value=100.0,
                                step=0.5,
                                format="%.1f%%",
                            ),
                        },
                        hide_index=True,
                        use_container_width=True,
                        key=f"editor_desc_{rut_sel}_{filtro_mat}",
                    )

                    if st.button("💾 Guardar Descuentos del Cliente", type="primary"):
                        try:
                            n_cambios = guardar_descuentos_cliente_lote(
                                rut_sel, editados_desc, df_base_vista
                            )
                            st.success(f"✅ Se guardaron {n_cambios} descuento(s) para {rut_sel}.")
                            st.rerun()
                        except Exception as e:
                            st.error(f"Error al guardar descuentos: {e}")

                st.markdown("---")
                st.markdown(f"#### 🗂️ Cotizaciones Guardadas para RUT **{rut_sel}**")
                _render_tabla_historial_cliente(rut_sel, prefijo_key="admin_hist")

        # --- TAB 2: PRECIOS BASE POR MATERIAL ---
        with tab_precios:
            st.subheader("🛠️ Editar Precios Base por Material (USD / Kg)")
            st.caption(
                "Modifica los precios base kilo USD directamente en la tabla y presiona 'Guardar Cambios' para actualizar en Supabase."
            )

            if not DF_MATERIALES_RAW.empty:
                df_edit = DF_MATERIALES_RAW[["id", "material", "formato", "precio_base_usd"]].copy()

                edited_df = st.data_editor(
                    df_edit,
                    disabled=["id", "material", "formato"],
                    column_config={
                        "id": "ID",
                        "material": "Material",
                        "formato": "Formato / Variante / Aditivo",
                        "precio_base_usd": st.column_config.NumberColumn(
                            "Precio Base Kilo (USD)", format="$%.2f", min_value=0.0
                        ),
                    },
                    hide_index=True,
                    use_container_width=True,
                )

                if st.button("💾 Guardar Cambios de Precios en Base de Datos", type="primary"):
                    try:
                        cambios = 0
                        for _, row in edited_df.iterrows():
                            row_id = row["id"]
                            nuevo_precio = float(row["precio_base_usd"])
                            precio_orig = float(
                                DF_MATERIALES_RAW.loc[DF_MATERIALES_RAW["id"] == row_id, "precio_base_usd"].values[0]
                            )

                            if nuevo_precio != precio_orig:
                                supabase.table("materiales_precios").update(
                                    {"precio_base_usd": nuevo_precio}
                                ).eq("id", row_id).execute()
                                cambios += 1

                        cargar_estructura_materiales.clear()
                        st.success(f"✅ Se actualizaron {cambios} precio(s) correctamente.")
                        st.rerun()
                    except Exception as e:
                        st.error(f"Error al guardar cambios: {e}")
            else:
                st.info("No hay datos de materiales registrados en la base de datos.")

        # --- TAB 3: DÓLAR OBSERVADO ---
        with tab_dolar:
            st.subheader("💵 Configuración Global del Dólar Observado")
            col_d1, col_d2 = st.columns([2, 1])
            nuevo_dolar = col_d1.number_input(
                "Dólar Observado Actual ($ CLP)",
                value=float(dolar),
                min_value=1.0,
                step=0.5,
                format="%.2f",
            )
            if col_d2.button("💾 Actualizar Dólar en BD", type="primary"):
                if actualizar_dolar_observado(nuevo_dolar):
                    st.success(f"Dólar actualizado y guardado en Supabase a ${nuevo_dolar:,.2f} CLP")
                    st.rerun()
