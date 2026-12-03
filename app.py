from datetime import datetime
import html
import math
import os
import pandas as pd
import streamlit as st
import streamlit.components.v1 as components
from supabase import create_client

st.set_page_config(page_title="Cotizador Avanzado", layout="wide")


# --- OBTENER VARIABLES DE ENTORNO DE FORMA SEGURA ---
def get_secret(key_name, default_val=""):
    val = os.environ.get(key_name)
    if val:
        return val
    try:
        if key_name in st.secrets:
            return st.secrets[key_name]
    except Exception:
        pass
    return default_val


ADMIN_PASSWORD = get_secret("ADMIN_PASSWORD")
DOLAR_DEFAULT = 961.61


# --- 1. INICIALIZAR SUPABASE ---
@st.cache_resource
def init_supabase():
    url = get_secret("SUPABASE_URL")
    key = get_secret("SUPABASE_KEY")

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
        cant_item = float(item.get("Cant.", 1) or 1)
        items_limpios.append(
            {
                "descripcion": str(item.get("Descripción", "")),
                "cantidad": cant_item,
                "descuento": str(item.get("Descuento", "0.0%")),
                "neto_clp": round(neto_item, 2),
                "iva_clp": round(neto_item * 0.19, 2),
                "total_clp": round(neto_item * 1.19, 2),
            }
        )

    payload = {
        "cliente_rut": cliente_rut,
        "dolar_observado": float(dolar_valor),
        "fsc_nro": (meta_doc.get("fsc_nro") or "").strip() or None,
        "comuna": (meta_doc.get("comuna") or "").strip() or None,
        "giro": (meta_doc.get("giro") or "").strip() or None,
        "ciudad": (meta_doc.get("ciudad") or "").strip() or None,
        "rep_ventas": (meta_doc.get("rep_ventas") or "").strip() or None,
        "observaciones": (meta_doc.get("observaciones") or "").strip() or None,
        "total_neto": round(total_neto, 2),
        "total_iva": total_iva,
        "total_final": total_final,
        "items": items_limpios,
        "venta_concretada": None,
    }

    res = supabase.table("presupuestos").insert(payload).execute()
    if res.data:
        return res.data[0]
    return None


def obtener_presupuestos_por_cliente(cliente_rut: str) -> list[dict]:
    """Devuelve las cotizaciones guardadas para un RUT específico."""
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
    """Devuelve todas las cotizaciones guardadas en Supabase."""
    try:
        res = supabase.table("presupuestos").select("*").order("pres_nro", desc=True).execute()
        return res.data or []
    except Exception as e:
        st.error(f"Error al consultar cotizaciones para estadísticas: {e}")
        return []


def actualizar_estado_venta(pres_nro: int, vendida: bool | None) -> bool:
    """Actualiza en Supabase si el presupuesto se concretó en venta (True), no se concretó (False) o quedó pendiente (None)."""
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


def _formatear_estado_venta(valor) -> str:
    if valor is True:
        return "✅ Sí"
    if valor is False:
        return "❌ No"
    return "⏳ Pendiente"


# --- 5. EXPORTACIÓN COMERCIAL (FORMATO HTML IMPRIMIBLE / PDF) ---
def _fmt_clp(valor: float) -> str:
    return f"${valor:,.0f}".replace(",", ".")


def generar_html_cotizacion(
    cliente: dict,
    carrito: list[dict],
    meta_doc: dict,
) -> str:
    """Renderiza la plantilla HTML de cotización con los ítems del carrito y totales en CLP."""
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

    .ui-font {{
      font-family: 'Inter', sans-serif;
    }}

    .letter-sheet {{
      width: 215.9mm;
      min-height: 279.4mm;
      background: #ffffff;
      box-shadow: 0 10px 25px -5px rgba(0, 0, 0, 0.15), 0 8px 10px -6px rgba(0, 0, 0, 0.1);
      padding: 12mm 14mm;
      box-sizing: border-box;
      display: flex;
      flex-direction: column;
    }}

    .box-border-thick {{ border: 1.5px solid #000000; }}
    .border-bottom-thick {{ border-bottom: 1.5px solid #000000; }}
    .border-top-thick {{ border-top: 1.5px solid #000000; }}
    .border-left-thick {{ border-left: 1.5px solid #000000; }}
    .border-right-thick {{ border-right: 1.5px solid #000000; }}

    @media print {{
      @page {{
        size: letter portrait;
        margin: 8mm;
      }}
      body {{
        background: #ffffff !important;
        padding: 0 !important;
        margin: 0 !important;
      }}
      .no-print {{
        display: none !important;
      }}
      .sheet-wrapper {{
        padding: 0 !important;
        margin: 0 !important;
        display: block !important;
      }}
      .letter-sheet {{
        width: 100%;
        min-height: 262mm;
        box-shadow: none !important;
        padding: 4mm 6mm;
        margin: 0 auto;
      }}
    }}

    @media screen and (max-width: 840px) {{
      .sheet-wrapper {{
        overflow-x: auto;
        justify-content: flex-start;
      }}
    }}
  </style>
</head>
<body class="bg-slate-200 text-black min-h-screen flex flex-col">

  <header class="no-print ui-font sticky top-0 z-50 bg-slate-900 text-white border-b border-slate-700 shadow-md">
    <div class="max-w-5xl mx-auto px-4 py-3 flex flex-wrap items-center justify-between gap-3">
      <div class="flex items-center gap-3">
        <div class="w-8 h-8 rounded-lg bg-emerald-600 flex items-center justify-center font-bold text-sm">
          MP
        </div>
        <div>
          <h1 class="text-sm font-semibold leading-tight">Vista Previa: FORMATO COTIZACION.xls</h1>
          <p class="text-xs text-slate-400">Mecánica Plástica Limitada &bull; Formato Carta</p>
        </div>
      </div>

      <div class="flex items-center gap-2.5">
        <span id="copyFeedback" class="hidden text-xs font-medium text-emerald-400 bg-emerald-950/80 border border-emerald-700 px-2.5 py-1.5 rounded-lg">
          ¡Código HTML copiado!
        </span>

        <button
          type="button"
          onclick="copyHtmlCode()"
          class="inline-flex items-center gap-2 px-3.5 py-2 text-xs font-medium bg-slate-800 hover:bg-slate-700 active:bg-slate-600 text-slate-100 border border-slate-600 rounded-lg transition cursor-pointer"
          title="Copiar código HTML completo al portapapeles">
          Copiar HTML
        </button>

        <button
          type="button"
          onclick="window.print()"
          class="inline-flex items-center gap-2 px-4 py-2 text-xs font-semibold bg-emerald-600 hover:bg-emerald-500 active:bg-emerald-700 text-white rounded-lg shadow-sm transition cursor-pointer"
          title="Imprimir o guardar como PDF">
          Imprimir / Guardar PDF
        </button>
      </div>
    </div>
  </header>

  <main class="sheet-wrapper flex-1 flex justify-center items-start py-6 px-4">
    <article id="quotationDocument" class="letter-sheet text-[11.5px] leading-[1.35] text-black select-text">

      <!-- 1. ENCABEZADO -->
      <section class="box-border-thick flex justify-between items-center px-3 py-2 mb-2.5 gap-3">
        <div class="w-[175px] h-[82px] flex items-center justify-center shrink-0">
          <svg viewBox="0 0 280 128" class="w-full h-full" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="Logo Mecánica Plástica - Plásticos Técnicos">
            <defs>
              <linearGradient id="mpGreenGrad" x1="0%" y1="0%" x2="100%" y2="100%">
                <stop offset="0%" stop-color="#0b6b3a"/>
                <stop offset="100%" stop-color="#074d29"/>
              </linearGradient>
              <linearGradient id="gearGrayGrad" x1="0%" y1="0%" x2="100%" y2="100%">
                <stop offset="0%" stop-color="#a3a8ad"/>
                <stop offset="100%" stop-color="#767b80"/>
              </linearGradient>
            </defs>

            <g transform="translate(62, 64)">
              <rect x="-41" y="-41" width="82" height="82" rx="14" ry="14" transform="rotate(45)" fill="#04331b" opacity="0.25" transform-origin="2 2"/>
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
                <circle cx="0" cy="-7.5" r="1.4" fill="#ffffff"/>
                <circle cx="7.5" cy="0" r="1.4" fill="#ffffff"/>
                <circle cx="0" cy="7.5" r="1.4" fill="#ffffff"/>
                <circle cx="-7.5" cy="0" r="1.4" fill="#ffffff"/>
              </g>
            </g>

            <text x="128" y="54" font-family="Impact, 'Arial Narrow', 'Helvetica Neue', sans-serif" font-size="37" font-weight="700" fill="#4b4f54" letter-spacing="-0.3" transform="scale(0.86, 1.08)">
              mecanica
            </text>
            <text x="128" y="88" font-family="Impact, 'Arial Narrow', 'Helvetica Neue', sans-serif" font-size="37" font-weight="700" fill="#0d7a36" letter-spacing="-0.3" transform="scale(0.86, 1.08)">
              plastica
            </text>
            <rect x="110.5" y="92" width="5.4" height="22" fill="#0d7a36"/>
            <text x="120" y="112" font-family="'Arial Narrow', Arial, sans-serif" font-size="13.5" font-weight="700" fill="#111827" letter-spacing="0.2">
              PLASTICOS TECNICOS
            </text>
          </svg>
        </div>

        <div class="flex-1 py-1 px-2 flex flex-col items-center justify-center text-center">
          <div class="font-bold text-[14px] tracking-wide uppercase mb-0.5">
            MECANICA PLASTICA LIMITADA
          </div>
          <div class="text-[11px]">Avda. Vicuña Mackenna Nº 1509 - 1511</div>
          <div class="text-[11px]">Santiago</div>
          <div class="text-[11px]">Fono: 223464400</div>
          <div class="text-[11px]">Rut : 83.048.600-3</div>
        </div>

        <div class="w-[180px] flex flex-col justify-center gap-2 shrink-0">
          <div class="flex items-center border border-black bg-[#e5e7eb] h-[26px]">
            <span class="font-bold text-[11px] px-2 whitespace-nowrap">PRES Nº:</span>
            <input type="text" value="{pres_nro}" aria-label="Número de Presupuesto" class="w-full h-full bg-transparent px-1.5 font-semibold text-[11px] outline-none">
          </div>
          <div class="flex items-center border border-black bg-[#e5e7eb] h-[26px]">
            <span class="font-bold text-[11px] px-2 whitespace-nowrap">FSC Nº:</span>
            <input type="text" value="{fsc_nro}" aria-label="Número de FSC" class="w-full h-full bg-transparent px-1.5 font-semibold text-[11px] outline-none">
          </div>
        </div>
      </section>

      <!-- 2. BLOQUE DE DATOS DEL CLIENTE -->
      <section class="box-border-thick py-2 px-3.5 mb-2.5">
        <div class="grid grid-cols-12 gap-x-4 text-[11.5px]">
          <div class="col-span-7 space-y-1">
            <div class="flex">
              <span class="w-[82px] font-normal shrink-0">Fecha</span>
              <span class="w-[14px] shrink-0">:</span>
              <span class="flex-1">{fecha_str}</span>
            </div>
            <div class="flex">
              <span class="w-[82px] font-normal shrink-0">Señor (es)</span>
              <span class="w-[14px] shrink-0">:</span>
              <span class="flex-1">{esc(cliente.get("razon_social", ""))}</span>
            </div>
            <div class="flex">
              <span class="w-[82px] font-normal shrink-0">Atención</span>
              <span class="w-[14px] shrink-0">:</span>
              <span class="flex-1">{esc(cliente.get("atencion", ""))}</span>
            </div>
            <div class="flex">
              <span class="w-[82px] font-normal shrink-0">Dirección</span>
              <span class="w-[14px] shrink-0">:</span>
              <span class="flex-1">{esc(cliente.get("direccion", ""))}</span>
            </div>
            <div class="flex">
              <span class="w-[82px] font-normal shrink-0">Comuna</span>
              <span class="w-[14px] shrink-0">:</span>
              <span class="flex-1">{comuna_str or "&nbsp;"}</span>
            </div>
            <div class="flex">
              <span class="w-[82px] font-normal shrink-0">Fono</span>
              <span class="w-[14px] shrink-0">:</span>
              <span class="flex-1">{esc(cliente.get("fono", ""))}</span>
            </div>
          </div>

          <div class="col-span-5 space-y-1">
            <div class="flex">
              <span class="flex-1">&nbsp;</span>
            </div>
            <div class="flex">
              <span class="w-[78px] font-normal shrink-0">RUT</span>
              <span class="w-[14px] shrink-0">:</span>
              <span class="flex-1">{esc(cliente.get("rut", ""))}</span>
            </div>
            <div class="flex">
              <span class="w-[78px] font-normal shrink-0">Giro</span>
              <span class="w-[14px] shrink-0">:</span>
              <span class="flex-1">{giro_str or "&nbsp;"}</span>
            </div>
            <div class="flex">
              <span class="w-[78px] font-normal shrink-0">Ciudad</span>
              <span class="w-[14px] shrink-0">:</span>
              <span class="flex-1">{ciudad_str or "&nbsp;"}</span>
            </div>
            <div class="flex">
              <span class="w-[78px] font-normal shrink-0">Rep Ventas</span>
              <span class="w-[14px] shrink-0">:</span>
              <span class="flex-1">{rep_ventas_str or "&nbsp;"}</span>
            </div>
            <div class="flex">
              <span class="flex-1">&nbsp;</span>
            </div>
          </div>
        </div>
      </section>

      <!-- 3. TÍTULO DE SECCIÓN -->
      <section class="box-border-thick py-1.5 px-3 text-center font-semibold text-[11.5px] mb-2.5 bg-[#f9fafb]">
        Nos es grato cotizar(les) lo siguiente
      </section>

      <!-- 4, 5 y 6. CUERPO PRINCIPAL DE LA COTIZACIÓN -->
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
            <tbody class="align-top">
              {cuerpo_tabla}
            </tbody>
          </table>
        </div>

        <div class="border-top-thick flex justify-end">
          <div class="w-[32%] border-left-thick">
            <div class="flex border-b border-black">
              <div class="w-1/2 py-1 px-2.5 font-bold text-left border-right-thick bg-[#f9fafb]">NETO :</div>
              <div class="w-1/2 py-1 px-2.5 text-right font-semibold tabular-nums">{_fmt_clp(total_neto)}</div>
            </div>
            <div class="flex border-b border-black">
              <div class="w-1/2 py-1 px-2.5 font-bold text-left border-right-thick bg-[#f9fafb]">IVA :</div>
              <div class="w-1/2 py-1 px-2.5 text-right font-semibold tabular-nums">{_fmt_clp(total_iva)}</div>
            </div>
            <div class="flex">
              <div class="w-1/2 py-1.5 px-2.5 font-bold text-left border-right-thick bg-[#f3f4f6]">TOTAL :</div>
              <div class="w-1/2 py-1.5 px-2.5 text-right font-bold tabular-nums bg-[#f3f4f6]">{_fmt_clp(total_final)}</div>
            </div>
          </div>
        </div>

        <div class="border-top-thick px-3 py-2 min-h-[68px] flex flex-col justify-between">
          <div class="text-[11.5px] font-medium">
            {obs_str}
          </div>
          <div class="h-4">&nbsp;</div>
        </div>
      </section>

      <!-- 7. PIE DE PÁGINA - APROBACIÓN DEL CLIENTE -->
      <footer class="flex justify-start">
        <div class="w-[330px] box-border-thick flex flex-col">
          <div class="px-3.5 py-2.5 space-y-2 text-[11px]">
            <div class="flex items-baseline">
              <span class="w-[54px] shrink-0">Nombre</span>
              <span class="w-[10px] shrink-0">:</span>
              <span class="flex-1 tracking-[1.5px] overflow-hidden whitespace-nowrap">..................................................</span>
            </div>
            <div class="flex items-baseline">
              <span class="w-[54px] shrink-0">RUT</span>
              <span class="w-[10px] shrink-0">:</span>
              <span class="flex-1 tracking-[1.5px] overflow-hidden whitespace-nowrap">..................................................</span>
            </div>
            <div class="flex items-baseline">
              <span class="w-[54px] shrink-0">Fecha</span>
              <span class="w-[10px] shrink-0">:</span>
              <span class="flex-1 tracking-[1.5px] overflow-hidden whitespace-nowrap">..................................................</span>
            </div>
            <div class="flex items-baseline pt-1">
              <span class="w-[54px] shrink-0">Firma</span>
              <span class="w-[10px] shrink-0">:</span>
              <span class="flex-1 tracking-[1.5px] overflow-hidden whitespace-nowrap">..................................................</span>
            </div>
          </div>
          <div class="bg-black text-white text-center font-bold text-[10.5px] py-1 tracking-wider uppercase border-top-thick">
            APROBACION DEL CLIENTE
          </div>
        </div>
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
          setTimeout(() => {{
            feedback.classList.add('hidden');
          }}, 2500);
        }}
      }} catch (err) {{
        console.error('Error al copiar el código HTML:', err);
      }}
    }}
  </script>
</body>
</html>
"""


def _render_tabla_historial_cliente(cliente_rut: str, prefijo_key: str):
    """Muestra las cotizaciones guardadas para `cliente_rut`, permite marcar venta (✅/❌) y descargar HTML."""
    cotizaciones = obtener_presupuestos_por_cliente(cliente_rut)
    if not cotizaciones:
        st.caption("Aún no hay cotizaciones guardadas para este RUT.")
        return

    resumen_filas = []
    for c in cotizaciones:
        items_c = c.get("items") or []
        resumen_filas.append(
            {
                "PRES Nº": c.get("pres_nro"),
                "Venta": _formatear_estado_venta(c.get("venta_concretada")),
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

    meta_guardada = {
        "pres_nro": pres_nro_sel,
        "fsc_nro": cot_sel.get("fsc_nro", ""),
        "fecha": str(cot_sel.get("fecha_emision", "")),
        "comuna": cot_sel.get("comuna", ""),
        "giro": cot_sel.get("giro", ""),
        "ciudad": cot_sel.get("ciudad", ""),
        "rep_ventas": cot_sel.get("rep_ventas", ""),
        "observaciones": cot_sel.get("observaciones") or "Plazo de entrega por confirmar con la orden de compra",
    }

    html_guardado = generar_html_cotizacion(cliente=cli_data, carrito=items_guardados, meta_doc=meta_guardada)
    st.download_button(
        label=f"⬇️ Descargar PRES Nº {pres_nro_sel} (.html)",
        data=html_guardado.encode("utf-8"),
        file_name=f"cotizacion_{cliente_rut}_PRES_{pres_nro_sel}.html",
        mime="text/html",
        key=f"{prefijo_key}_dl_{pres_nro_sel}",
    )


# --- 6. GESTIÓN DEL ESTADO (SESSION STATE) ---
if "cliente_actual" not in st.session_state:
    st.session_state.cliente_actual = None
if "cliente_en_bd" not in st.session_state:
    st.session_state.cliente_en_bd = False
if "carrito" not in st.session_state:
    st.session_state.carrito = []
if "admin_autenticado" not in st.session_state:
    st.session_state.admin_autenticado = False
if "mostrar_vista_pdf" not in st.session_state:
    st.session_state.mostrar_vista_pdf = False
if "presupuesto_emitido" not in st.session_state:
    st.session_state.presupuesto_emitido = None


def cliente_completo(cli):
    campos = ["rut", "razon_social", "atencion", "fono", "direccion", "correo"]
    return all(cli.get(c) and str(cli.get(c)).strip() != "" for c in campos)


def cerrar_sesion_cliente():
    st.session_state.cliente_actual = None
    st.session_state.cliente_en_bd = False
    st.session_state.carrito = []
    st.session_state.mostrar_vista_pdf = False
    st.session_state.presupuesto_emitido = None
    st.rerun()


def limpiar_texto_filtro(texto: str) -> str:
    return texto.replace(",", " ").strip()


# --- 7. BARRA LATERAL (NAVEGACIÓN) ---
st.sidebar.title("📌 Menú Principal")
opcion_menu = st.sidebar.radio(
    "Selecciona una opción:",
    ["🧮 Cotizador", "📊 Estadistica", "🔑 Panel Administrador"],
)
dolar = obtener_dolar_observado()
st.sidebar.metric("💵 Dólar Observado (BD)", f"${dolar:,.2f} CLP")


# =====================================================================
# OPCIÓN 1: COTIZADOR (VENDEDOR)
# =====================================================================
if opcion_menu == "🧮 Cotizador":
    st.title("⚙️ Sistema de Cotización y Gestión")

    if not ESTRUCTURA_MATERIALES:
        st.warning("No se encontraron materiales en la base de datos. Asegúrate de haber ejecutado el script SQL en Supabase.")
        st.stop()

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
        st.info(f"👤 **Cliente Activo:** {cli['razon_social']} (RUT: {cli['rut']}) - {cli['correo']}")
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
            .eq
