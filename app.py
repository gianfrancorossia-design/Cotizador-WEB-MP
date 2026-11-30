import math
import os
import pandas as pd
import streamlit as st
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


# --- 4. FUNCIONES DE CLIENTES Y DESCUENTOS (ADMIN) ---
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


# --- 5. GESTIÓN DEL ESTADO (SESSION STATE) ---
if "cliente_actual" not in st.session_state:
    st.session_state.cliente_actual = None
if "cliente_en_bd" not in st.session_state:
    st.session_state.cliente_en_bd = False
if "carrito" not in st.session_state:
    st.session_state.carrito = []
if "admin_autenticado" not in st.session_state:
    st.session_state.admin_autenticado = False


def cliente_completo(cli):
    campos = ["rut", "razon_social", "atencion", "fono", "direccion", "correo"]
    return all(cli.get(c) and str(cli.get(c)).strip() != "" for c in campos)


def cerrar_sesion_cliente():
    st.session_state.cliente_actual = None
    st.session_state.cliente_en_bd = False
    st.session_state.carrito = []
    st.rerun()


def limpiar_texto_filtro(texto: str) -> str:
    return texto.replace(",", " ").strip()


# --- 6. BARRA LATERAL (NAVEGACIÓN) ---
st.sidebar.title("📌 Menú Principal")
opcion_menu = st.sidebar.radio("Selecciona una opción:", ["🧮 Cotizador", "🔑 Panel Administrador"])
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
            .eq("tipo_formato", formato_sel)
            .execute()
        )

        descuento_guardado = float(res_desc.data[0]["descuento_porcentaje"]) if res_desc.data else 0.0
        desc_id_guardado = res_desc.data[0]["id"] if res_desc.data else None

        descuento_aplicado = st.number_input(
            "Descuento a Aplicar (%)",
            value=descuento_guardado,
            min_value=0.0,
            max_value=100.0,
            key=f"desc_{cli['rut']}_{material_sel}_{formato_sel}",
        )

        densidad = ESTRUCTURA_MATERIALES[material_sel]["densidad"]
        precio_kilo_clp = precio_base_usd * dolar * (1 - descuento_aplicado / 100.0)
        factor_corte = 1.20 if tipo_venta == "Dimensionado (Trozo)" else 1.00

        subtotal_neto = 0.0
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
            valor_cm_lineal = ((kg_metro * precio_kilo_clp) / 100.0) * factor_corte
            subtotal_neto = valor_cm_lineal * largo_cm
            descripcion_item = f"{material_sel} {formato_sel} Ø{diametro_mm}mm x {largo_cm}cm ({tipo_venta})"
            st.caption(f"Peso est. metro: {kg_metro:.2f} kg | Valor cm lineal: ${valor_cm_lineal:.1f}")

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
            precio_cm2 = ((kg_plancha_entera * precio_kilo_clp) / (100.0 * 300.0)) * factor_corte
            area_cm2 = ancho_cm * largo_cm
            subtotal_neto = precio_cm2 * area_cm2
            descripcion_item = f"{material_sel} {formato_sel} {espesor_mm}mm [{ancho_cm}cm x {largo_cm}cm] ({tipo_venta})"
            st.caption(f"Área cotizada: {area_cm2:,.0f} cm² | Valor cm²: ${precio_cm2:.2f}")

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
                    "Cant.": 1,
                    "Descuento": f"{descuento_aplicado}%",
                    "Neto (CLP)": subtotal_neto,
                    "IVA (CLP)": subtotal_neto * 0.19,
                    "Total (CLP)": subtotal_neto * 1.19,
                }
            )
            st.rerun()

        # --- RESUMEN DE CARRITO ---
        st.markdown("---")
        st.subheader("🛒 Resumen de Cotización Actual")

        if len(st.session_state.carrito) > 0:
            df_carrito = pd.DataFrame(st.session_state.carrito)

            st.dataframe(
                df_carrito.style.format(
                    {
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

            st.success(f"### Total Cotización: ${total_final:,.0f} CLP (Neto: ${total_neto:,.0f} + IVA)")

            if st.button("🗑️ Vaciar Carrito"):
                st.session_state.carrito = []
                st.rerun()
        else:
            st.write("El carrito está vacío.")


# =====================================================================
# OPCIÓN 2: PANEL DE ADMINISTRADOR (EXCLUSIVO)
# =====================================================================
elif opcion_menu == "🔑 Panel Administrador":
    st.title("🔑 Panel de Administración y Configuración")

    if not st.session_state.admin_autenticado:
        with st.form("form_login_admin"):
            st.subheader("Ingreso con Credenciales de Administrador")
            pass_input = st.text_input("Contraseña de Administrador", type="password")
            if st.form_submit_button("Ingresar"):
                if ADMIN_PASSWORD and pass_input == ADMIN_PASSWORD:
                    st.session_state.admin_autenticado = True
                    st.success("Acceso concedido.")
                    st.rerun()
                elif not ADMIN_PASSWORD:
                    st.error("Configura ADMIN_PASSWORD en las variables de entorno antes de iniciar sesión.")
                else:
                    st.error("Contraseña incorrecta.")
    else:
        st.sidebar.button(
            "🔒 Cerrar Sesión Admin",
            on_click=lambda: st.session_state.update({"admin_autenticado": False}),
        )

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
