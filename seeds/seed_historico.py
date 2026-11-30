# -*- coding: utf-8 -*-
"""Historial de 6 meses a partir de los datos reales de Odoo, con datos erroneos para probar el ETL.

Un solo comando (en el servidor: el servicio `seed-historico` de compose, o SEED_HISTORICO=true en `seed`):

    python seeds/seed_historico.py [--meses 6] [--dias-por-lote 2] [--sin-errores] [--sin-gps] [--plan] [--reiniciar]

Toma de Odoo lo real (catalogo activo, zonas con su centro, bodega, vehiculos con conductor, cobertura y lo que ya se
vendio) y con seeds/data/historico.json arma:
  1. Clientes simulados alrededor del centro de cada zona real, dentro de la cobertura de la bodega (ref CLH-*).
  2. Pedidos de los ultimos `--meses` meses hasta ayer (ref PED-*), confirmados, facturados y cobrados, con su
     entrega, su ruta de despacho (una por vehiculo con conductor) y el resultado de cada parada. Lo hace el modulo
     logistica_demo dentro de Odoo, por lotes de dias (cada llamada debe terminar antes del limite de Odoo).
     Se marcan como datos REALES para el ETL (no usan los prefijos H-/HOY- del demo).
  3. El GPS de cada ruta en Traccar (OsmAnd, con la hora historica).
  4. Datos erroneos a proposito (pedidos ERR-*, clientes CLHERR-*, un GPS sin vehiculo...) que el ETL debe
     rechazar o corregir. El detalle queda en el parametro de Odoo logistica_demo.errores_inyectados.

Idempotente: lo ya cargado se omite (parametros logistica_demo.historial_hasta, gps_hasta, errores_version y
gps_errores). `--reiniciar` borra el historial y los errores. Solo biblioteca estandar.
"""
import argparse
import http.client
import json
import math
import os
import random
import sys
import time
import unicodedata
import urllib.parse
import xmlrpc.client
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

DIRECTORIO = os.path.dirname(os.path.abspath(__file__))
# seed.py importa `schema` como modulo suelto: la carpeta seeds/ va en el path (como script y desde las pruebas).
if DIRECTORIO not in sys.path:
    sys.path.insert(0, DIRECTORIO)
import gps_historico as gps  # noqa: E402
import seed  # noqa: E402

CONFIG = os.path.join(DIRECTORIO, 'data', 'historico.json')
PARAM_HASTA = 'logistica_demo.historial_hasta'
PARAM_GPS_HASTA = 'logistica_demo.gps_hasta'
PARAM_GPS_ERRORES = 'logistica_demo.gps_errores'
UID_HUERFANO = 'GPS-HUERFANO-01'
KNOTS_POR_KMH = 0.539957
RADIO_ZONA_KM = 4.0          # igual que el ETL: mas lejos de todo centro, la zona es "otra"

NOMBRES = ('María', 'José', 'Luis', 'Ana', 'Carlos', 'Gabriela', 'Jorge', 'Paola', 'Diego', 'Verónica', 'Andrés',
           'Fernanda', 'Santiago', 'Daniela', 'Javier', 'Carolina', 'Pablo', 'Mónica', 'Ricardo', 'Lucía', 'Mateo',
           'Valeria', 'Sebastián', 'Camila', 'Esteban', 'Rosa', 'Patricio', 'Elena', 'Fabián', 'Silvia')
APELLIDOS = ('Villacís', 'Pérez', 'Torres', 'Moyolema', 'Sánchez', 'Naranjo', 'Altamirano', 'Barrionuevo', 'Garcés',
             'Lalama', 'Mayorga', 'Freire', 'Jácome', 'Tamayo', 'Paredes', 'Solís', 'Cevallos', 'Robalino', 'Haro',
             'Viteri', 'Chimbo', 'Pazmiño', 'Mera', 'Ortiz', 'Llerena', 'Guevara', 'Castro', 'Silva', 'Acosta')
NEGOCIO = {
    'restaurante': ('Restaurante', ('El Fogón', 'Sabor Andino', 'La Casona', 'Don Pepe', 'Los Arrieros',
                                    'La Tulpa', 'El Rincón Ambateño', 'Mama Rosa')),
    'cafeteria': ('Cafetería', ('Dulce Aroma', 'El Grano', 'La Pradera', 'Ficoa Café', 'Pan y Café',
                                'Rincón del Café', 'Café del Parque', 'Las Flores', 'Tentaciones')),
    'institucion': ('', ('Colegio San Alfonso', 'Unidad Educativa Ambato', 'Centro de Salud Huachi',
                         'Guardería Pequeños Pasos', 'Fundación Esperanza', 'Escuela Juan Montalvo',
                         'Instituto Bolívar', 'Asilo San José', 'Club Deportivo Ambato')),
    'oficina': ('', ('Contadores Asociados', 'Estudio Jurídico Mera', 'Constructora Andina', 'Seguros Tungurahua',
                     'Agencia Viajes Sol', 'Consultora TecnoAmbato', 'Notaría Segunda', 'Inmobiliaria Pinllo',
                     'Clínica Dental Sonrisa', 'Laboratorio Vida', 'Óptica Visión', 'Imprenta Moderna',
                     'Cooperativa El Ahorro', 'Despacho Arquitectos')),
}
CALLES = ('Av. Cevallos', 'Av. Los Chasquis', 'Calle Bolívar', 'Calle Rocafuerte', 'Av. Atahualpa',
          'Calle Montalvo', 'Av. El Rey', 'Calle Quito', 'Av. Los Guaytambos', 'Calle Espejo', 'Av. Indoamérica',
          'Calle Mera', 'Av. Bolivariana', 'Calle Castillo', 'Av. Víctor Hugo')


class ErrorHistorico(RuntimeError):
    """Fallo con un mensaje listo para mostrar (sin credenciales)."""


class Odoo(seed.ClienteOdoo):
    """Cliente XML-RPC de seed.py que ademas se puede llamar como el de gps_historico: odoo(modelo, metodo, args)."""

    def __call__(self, modelo, metodo, args, kwargs=None):
        return self.ejecutar(modelo, metodo, args, kwargs)


def _log(mensaje):
    print(f'[{datetime.now():%H:%M:%S}] {mensaje}', flush=True)


# ---------------------------------------------------------------------------------------------------- calculos puros
def km(a, b):
    return gps.haversine_km(a[0], a[1], b[0], b[1])


def zona_de(punto, zonas):
    """Codigo de la zona mas cercana (como el ETL); 'otra' si esta a mas de RADIO_ZONA_KM de todos los centros."""
    cercana = min(zonas, key=lambda z: km(punto, (z['lat'], z['lon'])))
    return cercana['code'] if km(punto, (cercana['lat'], cercana['lon'])) <= RADIO_ZONA_KM else 'otra'


def _sin_acentos(texto):
    return ''.join(c for c in unicodedata.normalize('NFD', texto) if unicodedata.category(c) != 'Mn')


def generar_clientes(config, zonas, bodega, cobertura_km, semilla):
    """Clientes deterministas: grupos (perfil, segmento) de historico.json repartidos por zona segun su peso."""
    rnd = random.Random(f'{semilla}-clientes')
    pesos = config['zonas_peso']
    centros = {z['code']: z for z in zonas}
    codigos = [c for c in pesos if c in centros]
    if not codigos:
        raise ErrorHistorico('ninguna zona de historico.json existe en Odoo (logistica.zona)')
    clientes, n, usados = [], 0, set()
    for grupo in config['grupos']:
        for _ in range(grupo['cantidad']):
            n += 1
            zona = rnd.choices(codigos, weights=[pesos[c] for c in codigos])[0]
            centro = centros[zona]
            for _intento in range(50):
                dist = abs(rnd.gauss(0, config['sigma_km']))
                rumbo = rnd.uniform(0, 2 * math.pi)
                punto = gps.desplazar(centro['lat'], centro['lon'], dist, rumbo)
                if 0.3 <= km(punto, bodega) <= cobertura_km:
                    break
            else:
                punto = (centro['lat'], centro['lon'])
            if grupo['tipo'] == 'empresa':
                prefijo, nombres = NEGOCIO[grupo['perfil']]
                base = rnd.choice(nombres)
                nombre = f'{prefijo} {base}'.strip()
                while nombre in usados:
                    nombre = f'{prefijo} {base} {rnd.choice(("Centro", "Norte", "Sur", "2", "Express"))}'.strip()
            else:
                nombre = f'{rnd.choice(NOMBRES)} {rnd.choice(APELLIDOS)} {rnd.choice(APELLIDOS)}'
                while nombre in usados:
                    nombre = f'{rnd.choice(NOMBRES)} {rnd.choice(APELLIDOS)} {rnd.choice(APELLIDOS)}'
            usados.add(nombre)
            correo = _sin_acentos(nombre.lower()).replace(' ', '.') + '@example.com'
            clientes.append({
                'ref': f'CLH-{n:03d}', 'name': nombre, 'tipo': grupo['tipo'], 'perfil': grupo['perfil'],
                'segmento': grupo['segmento'], 'calle': f'{rnd.choice(CALLES)} {rnd.randint(1, 1999)}',
                'sector': centro['name'], 'ciudad': 'Ambato', 'zona': zona_de(punto, zonas),
                'telefono': '09' + ''.join(str(rnd.randint(0, 9)) for _ in range(8)), 'email': correo,
                'latitud': round(punto[0], 7), 'longitud': round(punto[1], 7),
                'dia_preferido': rnd.randint(0, 5),
            })
    return clientes


def fechas(meses, hoy):
    """[desde, hasta]: `meses` meses (30.44 dias) hasta ayer."""
    hasta = hoy - timedelta(days=1)
    return hasta - timedelta(days=round(meses * 30.44)) + timedelta(days=1), hasta


def segmentos_con_fechas(segmentos, desde, meses):
    """desde_mes / hasta_mes (1..meses) -> fechas ISO que entiende logistica_demo."""
    salida = {}
    for nombre, seg in segmentos.items():
        if nombre.startswith('_'):
            continue
        seg = dict(seg)
        if 'desde_mes' in seg:
            seg['desde'] = (desde + timedelta(days=round((seg.pop('desde_mes') - 1) * 30.44))).isoformat()
        if 'hasta_mes' in seg:
            seg['hasta'] = (desde + timedelta(days=round(seg.pop('hasta_mes') * 30.44))).isoformat()
        salida[nombre] = seg
    return salida


def perfiles_validos(perfiles, codigos_activos, vendidos):
    """Quita los productos que ya no estan en el catalogo y refuerza los que de verdad se vendieron."""
    salida = {}
    for nombre, perfil in perfiles.items():
        perfil = json.loads(json.dumps(perfil))
        for clave in ('productos',):
            perfil[clave] = {c: p + (3 if c in vendidos else 0) for c, p in perfil[clave].items() if c in codigos_activos}
        if perfil.get('extras'):
            perfil['extras']['productos'] = {c: p for c, p in perfil['extras']['productos'].items()
                                             if c in codigos_activos}
            if not perfil['extras']['productos']:
                perfil.pop('extras')
        if perfil['productos']:
            salida[nombre] = perfil
    return salida


def pedidos_esperados(clientes, segmentos, dias_habiles):
    """Estimacion (sin estacionalidad) de pedidos en el periodo: solo para --plan."""
    semanas = dias_habiles / 6
    total = 0.0
    for c in clientes:
        seg = segmentos[c['segmento']]
        if seg.get('diario'):
            total += seg['probabilidad'] * dias_habiles
        else:
            total += seg['probabilidad'] * semanas / (seg.get('cada_semanas') or 1)
    return round(total)


def puntos_error(tipo, base, dia, cantidad, semilla):
    """Posiciones erroneas (OsmAnd) fuera del horario de reparto: (uid_destino, puntos). `base` = (lat, lon)."""
    rnd = random.Random(f'{semilla}-gps-{tipo}')
    t0 = datetime.combine(dia, datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=21)  # 16:00 local
    puntos, lat, lon = [], base[0], base[1]
    for i in range(cantidad):
        t = int((t0 + timedelta(seconds=30 * i)).timestamp())
        if tipo == 'velocidad_anomala':
            lat, lon = gps.desplazar(lat, lon, 0.05, rnd.uniform(0, 2 * math.pi))
            puntos.append({'lat': round(lat, 6), 'lon': round(lon, 6), 'speed': round(rnd.uniform(260, 340) *
                                                                                       KNOTS_POR_KMH, 1), 'timestamp': t})
        elif tipo == 'salto_gps':
            # punto normal, salto de ~50 km 30 s despues y vuelta: el del salto es imposible
            if i % 3 == 1:
                salto = gps.desplazar(base[0], base[1], rnd.uniform(40, 60), rnd.uniform(0, 2 * math.pi))
                puntos.append({'lat': round(salto[0], 6), 'lon': round(salto[1], 6), 'speed': 10, 'timestamp': t})
            else:
                lat, lon = gps.desplazar(base[0], base[1], rnd.uniform(0, 0.2), rnd.uniform(0, 2 * math.pi))
                puntos.append({'lat': round(lat, 6), 'lon': round(lon, 6), 'speed': 8, 'timestamp': t})
        elif tipo == 'coordenadas_cero':
            # GPS sin fijar posicion que reporta (0, 0) (punto en el oceano Atlantico)
            puntos.append({'lat': 0, 'lon': 0, 'speed': 0, 'timestamp': t})
        else:  # dispositivo_huerfano: un recorrido normal de un equipo que no esta en ningun vehiculo
            lat, lon = gps.desplazar(lat, lon, 0.12, rnd.uniform(0, 2 * math.pi))
            puntos.append({'lat': round(lat, 6), 'lon': round(lon, 6), 'speed': round(25 * KNOTS_POR_KMH, 1),
                           'timestamp': t})
    return puntos


# ---------------------------------------------------------------------------------------------------- Odoo
def leer_base(odoo):
    """Lo real que hay en Odoo y que sirve de base al historial."""
    productos = odoo.ejecutar('product.product', 'search_read',
                              [[('default_code', '!=', False), ('sale_ok', '=', True), ('active', '=', True),
                                ('description_sale', '!=', 'seed-error')]],
                              {'fields': ['default_code', 'list_price', 'categ_id']})
    zonas = odoo.ejecutar('logistica.zona', 'search_read', [[('active', '=', True)]],
                          {'fields': ['code', 'name', 'latitude', 'longitude']})
    zonas = [{'code': z['code'], 'name': z['name'], 'lat': z['latitude'], 'lon': z['longitude']}
             for z in zonas if z['latitude'] or z['longitude']]
    bodega = gps.leer_bodega(odoo)
    vehiculos = odoo.ejecutar('fleet.vehicle', 'search_read', [[('driver_id', '!=', False)]],
                              {'fields': ['license_plate', 'traccar_device_id']})
    config = odoo.ejecutar('logistica.configuracion', 'search_read', [[]], {'fields': ['coverage_radius_km'],
                                                                            'limit': 1})
    cobertura = (config[0].get('coverage_radius_km') if config else None) or 15.0
    lineas = odoo.ejecutar('sale.order.line', 'search_read',
                           [[('order_id.state', 'in', ['sale', 'done']), ('product_id', '!=', False)]],
                           {'fields': ['product_id'], 'limit': 5000})
    ids_vendidos = {l['product_id'][0] for l in lineas}
    vendidos = {p['default_code'] for p in productos if p['id'] in ids_vendidos}
    if not productos:
        raise ErrorHistorico('no hay productos activos con codigo en Odoo: corra antes seeds/seed.py')
    if not zonas:
        raise ErrorHistorico('no hay zonas con coordenadas en Odoo (logistica.zona)')
    if not vehiculos:
        raise ErrorHistorico('no hay vehiculos con conductor en Odoo: corra antes seeds/seed.py')
    return {'productos': productos, 'zonas': zonas, 'bodega': bodega, 'vehiculos': vehiculos,
            'cobertura_km': float(cobertura), 'vendidos': vendidos}


def cargar_historial(odoo, datos, dias_por_lote):
    hechos, inicio = 0, time.monotonic()
    while True:
        t = time.monotonic()
        r = odoo.ejecutar('logistica.demo', 'cargar_historial', [datos], {'max_dias': dias_por_lote})
        if r.get('reiniciado') is not None:
            _log(f"historial anterior borrado: {r['reiniciado']}")
            continue
        hechos += len(r['procesados'])
        if r['procesados']:
            _log(f"dias {r['procesados'][0]}..{r['procesados'][-1]} ({time.monotonic() - t:.0f} s); "
                 f"faltan {r['pendientes']}")
        if not r['pendientes']:
            break
    return {'dias': hechos, 'segundos': round(time.monotonic() - inicio)}


class EmisorOsmand:
    """Envia posiciones por OsmAnd reutilizando la conexion HTTP (keep-alive). Abrir una conexion por posicion agota
    los puertos del contenedor con decenas de miles de envios (Errno 99)."""

    def __init__(self, url):
        partes = urllib.parse.urlsplit(url)
        self._host, self._puerto = partes.hostname, partes.port or 80
        self._base = partes.path.rstrip('/')
        self._conexion = None

    def _conectar(self):
        self._conexion = http.client.HTTPConnection(self._host, self._puerto, timeout=15)

    def enviar(self, unique_id, punto):
        consulta = urllib.parse.urlencode({'id': unique_id, 'lat': punto['lat'], 'lon': punto['lon'],
                                           'speed': punto['speed'], 'timestamp': int(punto['timestamp'])})
        for intento in range(1, 6):
            try:
                if self._conexion is None:
                    self._conectar()
                self._conexion.request('GET', f'{self._base}/?{consulta}')
                respuesta = self._conexion.getresponse()
                respuesta.read()
                if respuesta.status != 200:
                    raise ErrorHistorico(f'OsmAnd respondio HTTP {respuesta.status}')
                if (respuesta.getheader('Connection') or '').lower() == 'close':
                    self.cerrar()
                return
            except (OSError, http.client.HTTPException) as error:
                self.cerrar()
                if intento == 5:
                    raise ErrorHistorico(f'no hay respuesta de OsmAnd ({error})') from None
                time.sleep(intento)

    def cerrar(self):
        if self._conexion is not None:
            self._conexion.close()
            self._conexion = None


def enviar_puntos(url, unique_id, puntos):
    emisor = EmisorOsmand(url)
    try:
        for punto in sorted(puntos, key=lambda p: p['timestamp']):
            emisor.enviar(unique_id, punto)
    finally:
        emisor.cerrar()
    return len(puntos)


def dias_con_gps(entorno, uids, desde):
    """{uniqueId: {fechas locales}} en que el equipo ya tiene posiciones en Traccar (GPS real o de un envio anterior
    cortado): esos dias no se mandan para no mezclar recorridos ni duplicar posiciones."""
    traccar = seed.ClienteTraccar(entorno['TRACCAR_URL'], entorno['TRACCAR_ADMIN_EMAIL'],
                                  entorno['TRACCAR_ADMIN_PASSWORD'])
    ids = {d['uniqueId']: d['id'] for d in traccar.llamar('GET', '/api/devices')}
    desde_txt = datetime.combine(desde, datetime.min.time()).strftime('%Y-%m-%dT%H:%M:%SZ')
    hasta_txt = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    salida = {}
    for uid in uids:
        if uid not in ids:
            continue
        posiciones = traccar.llamar('GET', f'/api/positions?deviceId={ids[uid]}&from={desde_txt}&to={hasta_txt}') or []
        salida[uid] = {(datetime.fromisoformat(p['fixTime'].replace('Z', '+00:00')) - timedelta(hours=5)).date()
                       for p in posiciones if p.get('fixTime')}
    return salida


def enviar_gps_rutas(odoo, entorno, desde, version, intervalo, ruido, hilos):
    """GPS de las rutas cerradas del historial que aun no se enviaron. Un hilo por vehiculo (cada uno en orden)."""
    hecho = odoo.ejecutar('ir.config_parameter', 'get_param', [PARAM_GPS_HASTA])
    hecho = date.fromisoformat(hecho) if hecho else None
    bodega = gps.leer_bodega(odoo)
    por_dispositivo, ultima = {}, None
    informe = {'rutas': 0, 'sin_horario': 0, 'sin_dispositivo': 0, 'dia_con_gps_previo': 0, 'posiciones': 0}
    rutas = gps.leer_rutas(odoo, desde, hecho, version=version)
    ocupados = dias_con_gps(entorno, {d for _r, _g, d in rutas if d}, desde) if rutas else {}
    for ruta, recorrido, dispositivo in rutas:
        if recorrido is None:
            informe['sin_horario'] += 1
            continue
        if not dispositivo:
            informe['sin_dispositivo'] += 1
            continue
        ultima = max(ultima or ruta['date'], ruta['date'])
        if date.fromisoformat(ruta['date']) in ocupados.get(dispositivo, ()):
            informe['dia_con_gps_previo'] += 1
            continue
        por_dispositivo.setdefault(dispositivo, []).extend(gps.puntos_gps(recorrido, bodega, intervalo, ruido))
        informe['rutas'] += 1
    if por_dispositivo:
        _log(f"GPS: {informe['rutas']} rutas, {sum(len(p) for p in por_dispositivo.values())} posiciones")
        with ThreadPoolExecutor(max_workers=max(1, hilos)) as grupo:
            enviados = grupo.map(lambda par: enviar_puntos(entorno['TRACCAR_OSMAND_URL'], par[0], par[1]),
                                 por_dispositivo.items())
            informe['posiciones'] = sum(enviados)
    if ultima:
        odoo.ejecutar('ir.config_parameter', 'set_param', [PARAM_GPS_HASTA, ultima])
    return informe


# ---------------------------------------------------------------------------------------------------- Traccar
def asegurar_dispositivo_huerfano(entorno):
    """Equipo GPS que no esta en ningun vehiculo; el usuario de integracion lo ve (asi el ETL lo extrae)."""
    traccar = seed.ClienteTraccar(entorno['TRACCAR_URL'], entorno['TRACCAR_ADMIN_EMAIL'],
                                  entorno['TRACCAR_ADMIN_PASSWORD'])
    existentes = {d['uniqueId']: d for d in traccar.llamar('GET', '/api/devices')}
    dispositivo = existentes.get(UID_HUERFANO) or traccar.llamar(
        'POST', '/api/devices', {'name': 'GPS sin vehiculo (prueba ETL)', 'uniqueId': UID_HUERFANO})
    usuario = {u['email']: u for u in traccar.llamar('GET', '/api/users')}.get(entorno['INTEGRATION_TRACCAR_EMAIL'])
    if usuario:
        vistos = {d['id'] for d in traccar.llamar('GET', f"/api/devices?userId={usuario['id']}")}
        if dispositivo['id'] not in vistos:
            traccar.llamar('POST', '/api/permissions', {'userId': usuario['id'], 'deviceId': dispositivo['id']})
    return UID_HUERFANO


SQL_DISTANCIAS = """
WITH s AS (
    SELECT p.id, p.deviceid, p.fixtime, p.latitude AS la, p.longitude AS lo,
           lag(p.latitude) OVER w AS la0, lag(p.longitude) OVER w AS lo0
    FROM tc_positions p
    WHERE p.deviceid = ANY(%(ids)s) AND p.fixtime >= '2000-01-01'
    WINDOW w AS (PARTITION BY p.deviceid ORDER BY p.fixtime, p.id)),
d AS (
    SELECT id, deviceid, fixtime,
           CASE WHEN la0 IS NULL THEN 0 ELSE 2 * 6371008.8 * asin(least(1, sqrt(
               power(sin(radians(la - la0) / 2), 2)
               + cos(radians(la0)) * cos(radians(la)) * power(sin(radians(lo - lo0) / 2), 2)))) END AS dist
    FROM s),
t AS (SELECT id, dist, sum(dist) OVER (PARTITION BY deviceid ORDER BY fixtime, id) AS tot FROM d)
UPDATE tc_positions p
SET attributes = (COALESCE(NULLIF(p.attributes, ''), '{}')::jsonb
                  || jsonb_build_object('distance', round(t.dist::numeric, 2),
                                        'totalDistance', round(t.tot::numeric, 2)))::text
FROM t WHERE p.id = t.id
"""


def recalcular_distancias(entorno, uids):
    """Distancia y odometro (totalDistance) de cada posicion respecto de la anterior del mismo equipo, en orden de
    fecha. Traccar los calcula al recibir cada posicion contra la ULTIMA que tiene el equipo: en un equipo que ya
    tenia GPS real mas reciente, todo el historial queda medido contra ese punto, el odometro no avanza y el informe
    de viajes los descarta. Se corrige en la base de Traccar y se ajusta el odometro del equipo por la API."""
    try:
        import psycopg2
    except ImportError:
        return {'omitido': 'sin psycopg2 (use la imagen logistica-etl: servicio seed-historico)'}
    if not entorno.get('TRACCAR_DB_PASSWORD'):
        return {'omitido': 'falta TRACCAR_DB_PASSWORD'}
    traccar = seed.ClienteTraccar(entorno['TRACCAR_URL'], entorno['TRACCAR_ADMIN_EMAIL'],
                                  entorno['TRACCAR_ADMIN_PASSWORD'])
    ids = {d['uniqueId']: d['id'] for d in traccar.llamar('GET', '/api/devices')}
    elegidos = sorted(ids[u] for u in uids if u in ids)
    conexion = psycopg2.connect(host=entorno.get('TRACCAR_DB_HOST') or 'db', port=5432,
                                dbname=entorno.get('TRACCAR_DB_NAME') or 'traccar',
                                user=entorno.get('TRACCAR_DB_USER') or 'traccar',
                                password=entorno['TRACCAR_DB_PASSWORD'])
    try:
        with conexion, conexion.cursor() as cur:
            cur.execute(SQL_DISTANCIAS, {'ids': elegidos})
            filas = cur.rowcount
            cur.execute("""SELECT DISTINCT ON (deviceid) deviceid,
                                  (COALESCE(NULLIF(attributes, ''), '{}')::jsonb->>'totalDistance')::float
                           FROM tc_positions WHERE deviceid = ANY(%s) AND fixtime >= '2000-01-01'
                           ORDER BY deviceid, fixtime DESC, id DESC""", (elegidos,))
            odometros = cur.fetchall()
    finally:
        conexion.close()
    for id_dispositivo, total in odometros:
        if total is not None:
            traccar.llamar('PUT', f'/api/devices/{id_dispositivo}/accumulators',
                           {'deviceId': id_dispositivo, 'totalDistance': total})
    return {'posiciones': filas, 'equipos': len(elegidos)}


def gps_de_vehiculos(odoo):
    """uniqueId de los equipos GPS que estan en un vehiculo de Odoo."""
    vinculados = [v['traccar_device_id'][0] for v in odoo.ejecutar(
        'fleet.vehicle', 'search_read', [[('traccar_device_id', '!=', False)]], {'fields': ['traccar_device_id']})]
    return sorted(d['unique_id'] for d in odoo.ejecutar('traccar.device', 'read', [vinculados],
                                                        {'fields': ['unique_id']}) if d['unique_id'])


def enviar_gps_errores(odoo, entorno, url_osmand, spec, desde, hasta, semilla, base):
    # version propia del GPS: reinyectar los errores de Odoo no vuelve a mandar (duplicar) las posiciones
    version = spec.get('version_gps') or spec.get('version') or 'errores-v1'
    if odoo.ejecutar('ir.config_parameter', 'get_param', [PARAM_GPS_ERRORES]) == version:
        return {'omitido': True}
    huerfano = asegurar_dispositivo_huerfano(entorno)
    reales = gps_de_vehiculos(odoo)
    if not reales:
        raise ErrorHistorico('no hay dispositivos GPS vinculados a vehiculos en Odoo (traccar.device)')
    rnd = random.Random(f'{semilla}-gps-errores')
    dias = [desde + timedelta(days=i) for i in range((hasta - desde).days + 1)]
    informe = {}
    for tipo, detalle in (spec.get('gps') or {}).items():
        cantidad = int(detalle.get('cantidad') or 0)
        if not cantidad:
            continue
        uid = huerfano if tipo == 'dispositivo_huerfano' else rnd.choice(reales)
        puntos = puntos_error(tipo, base, rnd.choice(dias), cantidad, semilla)
        informe[tipo] = enviar_puntos(url_osmand, uid, puntos)
    odoo.ejecutar('ir.config_parameter', 'set_param', [PARAM_GPS_ERRORES, version])
    return informe


# ---------------------------------------------------------------------------------------------------- main
def _argumentos(argv):
    a = argparse.ArgumentParser(description='Historial de 6 meses con datos erroneos para probar el ETL')
    a.add_argument('--meses', type=float, default=None, help='meses de historial (por defecto el de historico.json)')
    a.add_argument('--dias-por-lote', type=int, default=2, help='dias de historial por llamada a Odoo (2)')
    a.add_argument('--intervalo', type=int, default=60, help='segundos entre posiciones GPS (60)')
    a.add_argument('--ruido', type=float, default=8.0, help='ruido del GPS en metros (8)')
    a.add_argument('--hilos', type=int, default=4, help='vehiculos enviando GPS a la vez (4)')
    a.add_argument('--sin-errores', action='store_true', help='no inyecta datos erroneos')
    a.add_argument('--sin-gps', action='store_true', help='no envia posiciones a Traccar')
    a.add_argument('--plan', action='store_true', help='muestra lo que haria, sin escribir nada')
    a.add_argument('--reiniciar', action='store_true', help='borra el historial y los errores (y termina)')
    a.add_argument('--recalcular-odometro', action='store_true',
                   help='solo recalcula distancia y odometro de las posiciones en Traccar (y termina)')
    return a.parse_args(argv)


def _entorno(necesita_traccar):
    if not os.environ.get('ODOO_PASSWORD') and os.environ.get('ODOO_ADMIN_PASSWORD'):
        os.environ['ODOO_PASSWORD'] = os.environ['ODOO_ADMIN_PASSWORD']
    nombres = ['ODOO_URL', 'ODOO_DB', 'ODOO_USER', 'ODOO_PASSWORD']
    if necesita_traccar:
        nombres += ['TRACCAR_OSMAND_URL', 'TRACCAR_URL', 'TRACCAR_ADMIN_EMAIL', 'TRACCAR_ADMIN_PASSWORD',
                    'INTEGRATION_TRACCAR_EMAIL']
    faltan = [n for n in nombres if not os.environ.get(n)]
    if faltan:
        raise ErrorHistorico('faltan variables de entorno (revise .env): ' + ', '.join(faltan))
    entorno = {n: os.environ[n] for n in nombres}
    for opcional in ('TRACCAR_DB_HOST', 'TRACCAR_DB_NAME', 'TRACCAR_DB_USER', 'TRACCAR_DB_PASSWORD'):
        entorno[opcional] = os.environ.get(opcional) or ''
    return entorno


def ejecutar(args):
    with open(CONFIG, encoding='utf-8') as archivo:
        config = json.load(archivo)
    hist = dict(config['historial'])
    meses = args.meses or hist.pop('meses', 6)
    hist.pop('meses', None)
    entorno = _entorno(necesita_traccar=not (args.plan or args.reiniciar or args.sin_gps))
    odoo = Odoo(entorno['ODOO_URL'], entorno['ODOO_DB'], entorno['ODOO_USER'], entorno['ODOO_PASSWORD'])
    if args.reiniciar:
        return {'errores': odoo.ejecutar('logistica.demo', 'limpiar_errores', []),
                'historial': odoo.ejecutar('logistica.demo', 'reiniciar_historial', [])}

    base = leer_base(odoo)
    hoy = date.today()
    desde, hasta = fechas(meses, hoy)
    clientes = generar_clientes(config['clientes'], base['zonas'], base['bodega'], base['cobertura_km'],
                                hist['semilla'])
    segmentos = segmentos_con_fechas(config['segmentos'], desde, meses)
    perfiles = perfiles_validos(config['perfiles'], {p['default_code'] for p in base['productos']}, base['vendidos'])
    clientes = [c for c in clientes if c['perfil'] in perfiles]
    dias_habiles = sum(1 for i in range((hasta - desde).days + 1) if (desde + timedelta(days=i)).weekday() != 6)
    resumen = {
        'periodo': [desde.isoformat(), hasta.isoformat()], 'dias_habiles': dias_habiles,
        'base_real': {'productos': len(base['productos']), 'zonas': len(base['zonas']),
                      'vehiculos': len(base['vehiculos']), 'productos_vendidos': sorted(base['vendidos'])},
        'clientes': len(clientes), 'pedidos_estimados': pedidos_esperados(clientes, segmentos, dias_habiles),
        'errores': {t: d['cantidad'] for t, d in config['errores']['tipos'].items()},
        'errores_gps': {t: d['cantidad'] for t, d in config['errores'].get('gps', {}).items()},
    }
    if args.plan:
        return resumen
    if args.recalcular_odometro:
        return {'odometro': recalcular_distancias(entorno, gps_de_vehiculos(odoo) + [UID_HUERFANO])}

    seed._asegurar_modulo_demo(odoo, seed.Informe())
    _log(f"clientes: {odoo.ejecutar('logistica.demo', 'cargar_clientes', [clientes])}")
    datos = {
        'version_datos': config['version_datos'],
        'historial': {**hist, 'desde': desde.isoformat(), 'hasta': hasta.isoformat()},
        'segmentos': segmentos, 'perfiles': perfiles, 'clientes': clientes,
    }
    resumen['historial'] = cargar_historial(odoo, datos, args.dias_por_lote)

    if not args.sin_errores:
        spec = {'version': config['errores']['version'], 'semilla': hist['semilla'], 'desde': desde.isoformat(),
                'hasta': hasta.isoformat(), 'prefijo_clientes': hist['prefijo_clientes'],
                'tipos': {t: d['cantidad'] for t, d in config['errores']['tipos'].items()}}
        r = odoo.ejecutar('logistica.demo', 'inyectar_errores', [spec])
        resumen['errores_inyectados'] = 'ya estaban' if r['omitido'] else len(r['registros'])
        _log(f"errores en Odoo: {resumen['errores_inyectados']}")

    if not args.sin_gps:
        resumen['gps'] = enviar_gps_rutas(odoo, entorno, desde, hist['version_ruta'], args.intervalo, args.ruido,
                                          args.hilos)
        _log(f"GPS de rutas: {resumen['gps']}")
        if not args.sin_errores:
            resumen['gps_errores'] = enviar_gps_errores(odoo, entorno, entorno['TRACCAR_OSMAND_URL'],
                                                        config['errores'], desde, hasta, hist['semilla'],
                                                        base['bodega'])
            _log(f"GPS erroneo: {resumen['gps_errores']}")
        if resumen['gps'].get('posiciones') or not (resumen.get('gps_errores') or {}).get('omitido', True):
            resumen['odometro'] = recalcular_distancias(entorno, gps_de_vehiculos(odoo) + [UID_HUERFANO])
            _log(f"odometro de Traccar recalculado: {resumen['odometro']}")
    resumen['siguiente_paso'] = 'ETL completo: docker compose --profile etl run --rm etl run --mode full'
    return resumen


def main(argv=None):
    args = _argumentos(argv)
    try:
        resumen = ejecutar(args)
    except (ErrorHistorico, seed.ErrorSembrado, gps.ErrorGps) as error:
        print(f'seed_historico: {error}', file=sys.stderr)
        return 1
    except xmlrpc.client.Fault as error:
        lineas = [linea for linea in str(error.faultString).splitlines() if linea.strip()]
        print(f'seed_historico: Odoo rechazo la operacion: {lineas[-1] if lineas else "error sin detalle"}',
              file=sys.stderr)
        return 1
    except (OSError, xmlrpc.client.ProtocolError) as error:
        print(f'seed_historico: no se pudo conectar con Odoo o Traccar: {error}', file=sys.stderr)
        return 1
    print(json.dumps(resumen, indent=2, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
