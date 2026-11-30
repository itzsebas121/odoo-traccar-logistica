"""Carga de dimensiones en el DWH (tipo 1: el valor nuevo sobrescribe al anterior).

Limpieza de las dimensiones de Odoo: los nombres de clientes y ciudades se normalizan (espacios, mayusculas), un
cliente sin nombre recibe uno de reemplazo, y los registros repetidos (el mismo cliente o producto dado de alta dos
veces) se rechazan como `duplicado`: sus ventas y entregas se cargan con el registro original."""
from .. import staging
from ..transform import normalize as n
from ..transform import zonas as z

ETAPAS_CALIDAD = ("entrada", "duplicados", "validos", "rechazados", "transformados")
# Tabla de hechos donde se carga cada entidad del informe de calidad.
TABLA_DE_ENTIDAD = {
    "posicion": "fact_posicion_gps", "recorrido": "fact_recorridos", "ruta": "fact_rutas",
    "parada": "fact_paradas", "entrega": "fact_entregas", "venta": "fact_ventas",
}
# Decimales de las coordenadas al comparar clientes (3 = unos 100 m): el mismo nombre en el mismo punto de entrega.
DECIMALES_DUPLICADO = 3


class Contexto:
    """Estado de una corrida: lote, reloj, zona horaria, conteos y los mapas id de origen -> clave del DWH."""

    def __init__(self, lote_id, now, tz):
        self.lote_id, self.now, self.tz = lote_id, now, tz
        self.cargados = {}
        self.rechazados = {}
        self.omitidos = []
        self.zonas = []
        self.vehiculo = {}             # vehiculo_id_odoo -> sk
        self.conductor = {}            # conductor_id_odoo -> sk
        self.cliente = {}              # cliente_id_odoo -> sk
        self.producto = {}             # producto_id_odoo -> sk
        self.dispositivo = {}          # id del dispositivo en Traccar -> (vehiculo_sk, vehiculo_id_odoo)
        self.conductor_de_vehiculo = {}
        self.alias_cliente = {}        # cliente_id_odoo duplicado -> id del registro original
        self.alias_producto = {}       # producto_id_odoo duplicado -> id del registro original
        self._tiempos = set()
        # Informe de calidad por entidad (spec 5.4.7): entrada, duplicados, validos, rechazados, transformados.
        self._calidad = {}
        self._motivos = {}             # entidad -> {motivo de rechazo: cantidad}
        self._corregidos = {}          # entidad -> {correccion: cantidad}

    def contar(self, tabla, cantidad=1):
        self.cargados[tabla] = self.cargados.get(tabla, 0) + cantidad

    def _sumar(self, entidad, clave, cantidad):
        fila = self._calidad.setdefault(entidad, dict.fromkeys(ETAPAS_CALIDAD, 0))
        fila[clave] += cantidad

    def entrada(self, entidad, cantidad):
        """Filas que llegan a la carga desde staging (antes de quitar duplicados)."""
        self._sumar(entidad, "entrada", cantidad)

    def duplicados(self, entidad, cantidad):
        """Filas repetidas dentro del lote: se queda la ultima version de cada registro."""
        self._sumar(entidad, "duplicados", cantidad)

    def valido(self, entidad, cantidad=1):
        """Filas que pasaron las reglas de calidad (transform/quality.py)."""
        self._sumar(entidad, "validos", cantidad)

    def rechazado(self, entidad, cantidad=1, motivo=None):
        self._sumar(entidad, "rechazados", cantidad)
        if motivo:
            por_motivo = self._motivos.setdefault(entidad, {})
            por_motivo[motivo] = por_motivo.get(motivo, 0) + cantidad

    def corregido(self, entidad, correccion, cantidad=1):
        """Fila que se cargo despues de limpiarla (texto normalizado, nombre vacio, registro duplicado reasignado)."""
        por_tipo = self._corregidos.setdefault(entidad, {})
        por_tipo[correccion] = por_tipo.get(correccion, 0) + cantidad

    def transformado(self, entidad, cantidad=1):
        """Filas validas ya normalizadas y enriquecidas (UTC, unidades, zona, claves del DWH) listas para cargar.
        Una valida que no se transforma queda para otra corrida (p. ej. un viaje todavia en curso)."""
        self._sumar(entidad, "transformados", cantidad)

    def calidad(self):
        """{entidad: {entrada, duplicados, validos, rechazados, transformados, cargados}} de la corrida."""
        out = {}
        for entidad, fila in self._calidad.items():
            # las dimensiones (cliente, producto) no tienen tabla en `cargados`: lo cargado es lo transformado
            cargados = (self.cargados.get(TABLA_DE_ENTIDAD[entidad], 0) if entidad in TABLA_DE_ENTIDAD
                        else fila["transformados"])
            out[entidad] = dict(fila, cargados=cargados)
            if self._motivos.get(entidad):
                out[entidad]["motivos"] = dict(self._motivos[entidad])
            if self._corregidos.get(entidad):
                out[entidad]["corregidos"] = sum(self._corregidos[entidad].values())
                out[entidad]["correcciones"] = dict(self._corregidos[entidad])
        return out

    def zona(self, lat, lon):
        return z.zona_mas_cercana(self.zonas, lat, lon)


def ensure_tiempo(cur, ctx, dt):
    """Clave de dim_tiempo para el instante `dt` (crea la fila si falta). None si no hay fecha."""
    if dt is None:
        return None
    f = n.fila_tiempo(dt, ctx.tz)
    if f["sk"] not in ctx._tiempos:
        cur.execute(
            """INSERT INTO dim_tiempo (sk, fecha, anio, mes, dia, dia_semana, hora, fecha_local, hora_local,
                                       dia_semana_local, franja, fin_de_semana)
               VALUES (%(sk)s,%(fecha)s,%(anio)s,%(mes)s,%(dia)s,%(dia_semana)s,%(hora)s,%(fecha_local)s,
                       %(hora_local)s,%(dia_semana_local)s,%(franja)s,%(fin_de_semana)s)
               ON CONFLICT (sk) DO NOTHING""", f)
        ctx._tiempos.add(f["sk"])
    return f["sk"]


def leer_zonas(cur):
    cur.execute("SELECT sk, codigo, latitud, longitud, activa FROM dim_zona")
    return [dict(sk=r[0], codigo=r[1], lat=r[2], lon=r[3], activa=r[4]) for r in cur.fetchall()]


def asegurar_zonas_contrato(cur):
    """Crea (sin coordenadas) los codigos de zona del contrato que falten. Lo usa `simulate` cuando todavia no
    se han cargado las zonas de Odoo; la carga real las completa despues por codigo."""
    for codigo in z.CODIGOS_CONTRATO:
        cur.execute("INSERT INTO dim_zona (codigo, nombre) VALUES (%s,%s) ON CONFLICT (codigo) DO NOTHING",
                    (codigo, codigo.capitalize()))


def upsert_zonas(cur, filas):
    """dim_zona desde logistica.zona. Las zonas que Odoo ya no tiene quedan inactivas (los hechos las referencian)."""
    codigos = []
    for f in filas:
        codigo = n.texto(f.get("code"))
        if not codigo:
            continue
        lat, lon = n.coordenada(f.get("latitude"), f.get("longitude"))
        activa = f.get("active") is not False
        cur.execute(
            """INSERT INTO dim_zona (codigo, nombre, latitud, longitud, zona_id_odoo, activa)
               VALUES (%s,%s,%s,%s,%s,%s)
               ON CONFLICT (codigo) DO UPDATE SET nombre=EXCLUDED.nombre, latitud=EXCLUDED.latitud,
                 longitud=EXCLUDED.longitud, zona_id_odoo=EXCLUDED.zona_id_odoo, activa=EXCLUDED.activa""",
            (codigo, n.texto(f.get("name")) or codigo, lat, lon, f.get("id"), activa))
        codigos.append(codigo)
    cur.execute("UPDATE dim_zona SET activa=false WHERE zona_id_odoo IS NOT NULL AND codigo <> ALL(%s)", (codigos,))


def upsert_conductor(cur, ctx, cid, nombre):
    if cid is None:
        return None
    cur.execute(
        """INSERT INTO dim_conductor (conductor_id_odoo, nombre) VALUES (%s,%s)
           ON CONFLICT (conductor_id_odoo) DO UPDATE SET nombre = COALESCE(EXCLUDED.nombre, dim_conductor.nombre)
           RETURNING sk""", (cid, nombre))
    ctx.conductor[cid] = cur.fetchone()[0]
    return ctx.conductor[cid]


def upsert_cliente(cur, ctx, cid, nombre, ciudad=None, zona_sk=None):
    if cid is None:
        return None
    cur.execute(
        """INSERT INTO dim_cliente (cliente_id_odoo, nombre, ciudad, zona_sk) VALUES (%s,%s,%s,%s)
           ON CONFLICT (cliente_id_odoo) DO UPDATE
           SET nombre = COALESCE(EXCLUDED.nombre, dim_cliente.nombre),
               ciudad = COALESCE(EXCLUDED.ciudad, dim_cliente.ciudad),
               zona_sk = COALESCE(EXCLUDED.zona_sk, dim_cliente.zona_sk)
           RETURNING sk""", (cid, nombre, ciudad, zona_sk))
    ctx.cliente[cid] = cur.fetchone()[0]
    return ctx.cliente[cid]


def upsert_producto(cur, ctx, pid, nombre, referencia=None, categoria=None, precio=None):
    if pid is None:
        return None
    cur.execute(
        """INSERT INTO dim_producto (producto_id_odoo, nombre, referencia, categoria, precio_lista)
           VALUES (%s,%s,%s,%s,%s)
           ON CONFLICT (producto_id_odoo) DO UPDATE
           SET nombre = COALESCE(EXCLUDED.nombre, dim_producto.nombre),
               referencia = COALESCE(EXCLUDED.referencia, dim_producto.referencia),
               categoria = COALESCE(EXCLUDED.categoria, dim_producto.categoria),
               precio_lista = COALESCE(EXCLUDED.precio_lista, dim_producto.precio_lista)
           RETURNING sk""", (pid, nombre, referencia, categoria, precio))
    ctx.producto[pid] = cur.fetchone()[0]
    return ctx.producto[pid]


def upsert_vehiculo_simulado(cur, vid, placa):
    cur.execute(
        """INSERT INTO dim_vehiculo (vehiculo_id_odoo, placa, procedencia) VALUES (%s,%s,'SIMULADO')
           ON CONFLICT (vehiculo_id_odoo) DO UPDATE SET placa = EXCLUDED.placa RETURNING sk""", (vid, placa))
    return cur.fetchone()[0]


def _vehiculos(cur, ctx, odoo, traccar):
    """dim_vehiculo. El dispositivo sale de traccar.device de Odoo (traccar_device_id del vehiculo apunta a ese
    registro, cuyo campo traccar_id es el id en Traccar). Respaldo: dispositivo de Traccar con el nombre de la placa."""
    vehiculos = odoo.get("fleet.vehicle")
    if vehiculos is not None:
        id_traccar = {d["id"]: n.m2o_id(d.get("traccar_id")) for d in odoo.get("traccar.device") or []}
        por_nombre = {str(d.get("name") or "").upper(): d["id"] for d in (traccar or {}).get("devices") or []}
        for v in vehiculos:
            placa = n.texto(v.get("license_plate")) or n.texto(v.get("name"))
            dispositivo = id_traccar.get(n.m2o_id(v.get("traccar_device_id")))
            if dispositivo is None and placa:
                dispositivo = por_nombre.get(placa.upper())
            capacidad = n.numero(v.get("logistica_capacidad"))
            cur.execute(
                """INSERT INTO dim_vehiculo (vehiculo_id_odoo, placa, traccar_device_id, modelo, capacidad, procedencia)
                   VALUES (%s,%s,%s,%s,%s,'REAL')
                   ON CONFLICT (vehiculo_id_odoo) DO UPDATE
                   SET placa=EXCLUDED.placa, traccar_device_id=EXCLUDED.traccar_device_id, modelo=EXCLUDED.modelo,
                       capacidad=EXCLUDED.capacidad""",
                (v["id"], placa, dispositivo, n.m2o_nombre(v.get("model_id")),
                 int(capacidad) if capacidad is not None else None))
            cid = n.m2o_id(v.get("driver_id"))
            if cid is not None:
                upsert_conductor(cur, ctx, cid, n.m2o_nombre(v.get("driver_id")))
                ctx.conductor_de_vehiculo[v["id"]] = cid
    cur.execute("SELECT vehiculo_id_odoo, sk, traccar_device_id FROM dim_vehiculo WHERE procedencia='REAL'")
    for vid, sk, dispositivo in cur.fetchall():
        ctx.vehiculo[vid] = sk
        if dispositivo is not None:
            ctx.dispositivo[dispositivo] = (sk, vid)


def _rechazar_dim(scur, ctx, entidad, fuente_id, motivo, payload):
    if scur is not None:
        staging.reject(scur, ctx.lote_id, entidad, fuente_id, motivo, payload)
    ctx.rechazados[motivo] = ctx.rechazados.get(motivo, 0) + 1
    ctx.rechazado(entidad, motivo=motivo)


def clientes_duplicados(partners):
    """{id duplicado: id original}. Mismo cliente = mismo nombre (sin tildes, mayusculas ni espacios de mas) y
    mismo punto de entrega (a ~100 m). Gana el id mas bajo (el alta mas antigua). Los conductores no cuentan."""
    grupos = {}
    for p in partners:
        if p.get("is_driver"):
            continue
        nombre = n.clave_nombre(p.get("name"))
        lat, lon = n.coordenada(p.get("delivery_latitude"), p.get("delivery_longitude"))
        if nombre is None or lat is None:
            continue
        grupos.setdefault((nombre, round(lat, DECIMALES_DUPLICADO), round(lon, DECIMALES_DUPLICADO)), []).append(p["id"])
    alias = {}
    for ids in grupos.values():
        original = min(ids)
        alias.update({i: original for i in ids if i != original})
    return alias


def productos_duplicados(productos):
    """{id duplicado: id original}: el mismo codigo interno (default_code) en dos productos; gana el id mas bajo."""
    grupos = {}
    for p in productos:
        codigo = (n.texto(p.get("default_code")) or "").upper()
        if codigo:
            grupos.setdefault(codigo, []).append(p["id"])
    alias = {}
    for ids in grupos.values():
        original = min(ids)
        alias.update({i: original for i in ids if i != original})
    return alias


def _nombre_cliente(ctx, cid, crudo):
    """Nombre limpio del cliente; uno de reemplazo si viene vacio. Anota la correccion."""
    limpio = n.limpiar_nombre(crudo)
    if limpio is None:
        ctx.corregido("cliente", "nombre_vacio")
        return "Cliente sin nombre #%s" % cid
    if limpio != n.texto(crudo):
        ctx.corregido("cliente", "texto_normalizado")
    return limpio


def load_dimensions(cur, ctx, odoo, traccar, scur=None):
    """Carga todas las dimensiones a partir del estado actual de Odoo y deja los mapas de claves en `ctx`.
    `scur` (staging) recibe los rechazos de las dimensiones (registros duplicados)."""
    if odoo.get("logistica.zona") is not None:
        upsert_zonas(cur, odoo["logistica.zona"])
    ctx.zonas = leer_zonas(cur)

    partners = odoo.get("res.partner") or []
    ciudad, punto, nombre = {}, {}, {}
    for p in partners:
        ciudad[p["id"]] = n.limpiar_nombre(p.get("city"))
        punto[p["id"]] = n.coordenada(p.get("delivery_latitude"), p.get("delivery_longitude"))
        nombre[p["id"]] = p.get("name")
        if p.get("is_driver"):
            upsert_conductor(cur, ctx, p["id"], n.texto(p.get("name")))
    _vehiculos(cur, ctx, odoo, traccar)
    for r in odoo.get("logistica.ruta") or []:
        cid = n.m2o_id(r.get("driver_id"))
        if cid is not None and cid not in ctx.conductor:
            upsert_conductor(cur, ctx, cid, n.m2o_nombre(r.get("driver_id")))

    # clientes: quien compra (pedido) y quien recibe (entrega); su zona es la del ultimo destino conocido. Un
    # cliente repetido no se carga: sus hechos van al cliente original.
    alias = clientes_duplicados(partners)
    ctx.alias_cliente = alias
    vistos = set()

    def cliente(cid, nombre_m2o, lat, lon):
        if cid is None:
            return
        original = alias.get(cid, cid)
        if cid not in vistos:
            vistos.add(cid)
            ctx.entrada("cliente", 1)
            if original != cid:
                _rechazar_dim(scur, ctx, "cliente", cid, "duplicado",
                              {"id": cid, "nombre": nombre.get(cid, nombre_m2o), "original": original})
            else:
                ctx.valido("cliente")
        primera = original not in ctx.cliente
        if primera and original not in vistos:     # el original solo aparece a traves de su duplicado
            vistos.add(original)
            ctx.entrada("cliente", 1)
            ctx.valido("cliente")
        crudo = nombre[original] if original in nombre else nombre_m2o
        sk = upsert_cliente(cur, ctx, original, _nombre_cliente(ctx, original, crudo) if primera else None,
                            ciudad.get(original), ctx.zona(lat, lon))
        if primera:
            ctx.transformado("cliente")
        ctx.cliente[cid] = sk

    for o in odoo.get("sale.order") or []:
        cid = n.m2o_id(o.get("partner_id"))
        lat, lon = n.coordenada(o.get("delivery_latitude"), o.get("delivery_longitude"))
        if lat is None or not _valida(lat, lon):     # sin ubicacion valida: la de entrega del cliente
            lat, lon = punto.get(cid) or (None, None)
        cliente(cid, n.m2o_nombre(o.get("partner_id")), lat, lon)
    for e in odoo.get("logistica.entrega") or []:
        cid = n.m2o_id(e.get("partner_id"))
        lat, lon = n.coordenada(e.get("latitude"), e.get("longitude"))
        if lat is not None and not _valida(lat, lon):
            lat, lon = None, None
        cliente(cid, n.m2o_nombre(e.get("partner_id")), lat, lon)
    for cid in list(ctx.cliente):
        if cid in alias:
            ctx.corregido("cliente", "duplicado_reasignado")

    productos = odoo.get("product.product") or []
    alias_p = productos_duplicados(productos)
    ctx.alias_producto = alias_p
    for p in sorted(productos, key=lambda x: x["id"]):
        ctx.entrada("producto", 1)
        if p["id"] in alias_p:
            _rechazar_dim(scur, ctx, "producto", p["id"], "duplicado",
                          {"id": p["id"], "nombre": p.get("display_name"), "original": alias_p[p["id"]],
                           "codigo": p.get("default_code")})
            continue
        ctx.valido("producto")
        precio = n.numero(p.get("lst_price"))
        upsert_producto(cur, ctx, p["id"], " ".join((n.texto(p.get("display_name")) or "").split()) or None,
                        n.texto(p.get("default_code")), n.m2o_nombre(p.get("categ_id")), precio)
        ctx.transformado("producto")
    for dup, original in alias_p.items():
        if original in ctx.producto:
            ctx.producto[dup] = ctx.producto[original]
            ctx.corregido("producto", "duplicado_reasignado")
    for linea in odoo.get("sale.order.line") or []:
        pid = n.m2o_id(linea.get("product_id"))
        if pid is not None and pid not in ctx.producto:
            upsert_producto(cur, ctx, pid, n.m2o_nombre(linea.get("product_id")))


def _valida(lat, lon):
    return -90 <= lat <= 90 and -180 <= lon <= 180
