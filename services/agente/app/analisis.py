"""Consultas del asistente sobre el DWH que no están en el tablero: entregas fallidas, recorridos GPS, puntos para
mapas y el vínculo producto DWH ↔ producto de Odoo. Igual que el tablero, solo leen las vistas `v_bi_*`."""
from datetime import date

from . import tablero
from .tablero import CONDUCTOR, FILTRO, ZONA, _params, resolver

MAX_PUNTOS_RECORRIDO = 600
MAX_ENTREGAS_LISTADAS = 30


def entregas_fallidas(dwh, f):
    f = resolver(dwh, f)
    p = _params(f)
    donde = f'{FILTRO} AND {ZONA} AND {CONDUCTOR}'
    totales = dwh.consultar('fallidas_total', f"""
        SELECT COUNT(*) AS entregas, COUNT(*) FILTER (WHERE resultado = 'no_entregado') AS fallidas,
               COUNT(*) FILTER (WHERE resultado = 'entregado') AS entregadas,
               COUNT(*) FILTER (WHERE intentos > 1) AS con_reintentos
        FROM v_bi_entregas WHERE {donde}""", p)[0]
    por_motivo = dwh.consultar('fallidas_motivo', f"""
        SELECT COALESCE(NULLIF(btrim(motivo), ''), '(sin motivo)') AS motivo, COUNT(*) AS fallidas
        FROM v_bi_entregas WHERE {donde} AND resultado = 'no_entregado'
        GROUP BY 1 ORDER BY fallidas DESC LIMIT 15""", p)
    por_zona = dwh.consultar('fallidas_zona', f"""
        SELECT COALESCE(zona, '(sin zona)') AS zona, COUNT(*) AS entregas,
               COUNT(*) FILTER (WHERE resultado = 'no_entregado') AS fallidas,
               ROUND(100.0 * COUNT(*) FILTER (WHERE resultado = 'no_entregado') / NULLIF(COUNT(*), 0), 1)
                   AS tasa_fallo_pct
        FROM v_bi_entregas WHERE {donde} GROUP BY 1 ORDER BY fallidas DESC, entregas DESC LIMIT 20""", p)
    por_conductor = dwh.consultar('fallidas_conductor', f"""
        SELECT COALESCE(conductor, '(sin conductor)') AS conductor, COUNT(*) AS entregas,
               COUNT(*) FILTER (WHERE resultado = 'no_entregado') AS fallidas,
               ROUND(100.0 * COUNT(*) FILTER (WHERE resultado = 'no_entregado') / NULLIF(COUNT(*), 0), 1)
                   AS tasa_fallo_pct
        FROM v_bi_entregas WHERE {donde} GROUP BY 1 ORDER BY fallidas DESC, entregas DESC LIMIT 20""", p)
    recientes = dwh.consultar('fallidas_recientes', f"""
        SELECT fecha, cliente, zona, conductor, placa, COALESCE(NULLIF(btrim(motivo), ''), '(sin motivo)') AS motivo,
               intentos, procedencia
        FROM v_bi_entregas WHERE {donde} AND resultado = 'no_entregado'
        ORDER BY fecha DESC, entrega_id_odoo DESC LIMIT %(limite)s""", dict(p, limite=MAX_ENTREGAS_LISTADAS))
    entregas = int(totales['entregas'] or 0)
    fallidas = int(totales['fallidas'] or 0)
    return {'rango': tablero._rango(f),
            'resumen': {'entregas': entregas, 'fallidas': fallidas, 'entregadas': int(totales['entregadas'] or 0),
                        'con_reintentos': int(totales['con_reintentos'] or 0),
                        'tasa_fallo_pct': round(100.0 * fallidas / entregas, 1) if entregas else None},
            'por_motivo': por_motivo, 'por_zona': por_zona, 'por_conductor': por_conductor,
            'fallidas_recientes': recientes}


def vehiculos(dwh):
    return [r['placa'] for r in dwh.consultar('vehiculos_placas', """
        SELECT DISTINCT placa FROM v_bi_dim_vehiculo WHERE placa IS NOT NULL ORDER BY 1""")]


def _placa(dwh, placa):
    """Placa tal como está en el DWH (sin distinguir mayúsculas, espacios ni guiones)."""
    placas = vehiculos(dwh)
    limpia = ''.join(ch for ch in placa.upper() if ch.isalnum())
    for p in placas:
        if ''.join(ch for ch in p.upper() if ch.isalnum()) == limpia:
            return p
    raise ValueError(f'No hay un vehículo con placa «{placa}». Placas registradas: {", ".join(placas) or "(ninguna)"}')


def _muestrear(puntos, maximo):
    if len(puntos) <= maximo:
        return puntos
    paso = len(puntos) / maximo
    elegidos = [puntos[int(i * paso)] for i in range(maximo - 1)]
    return elegidos + [puntos[-1]]


def recorrido(dwh, placa, fecha=None):
    """Recorridos GPS de un vehículo en un día (por defecto, el último día con recorridos) y su trazo por ruta."""
    placa = _placa(dwh, placa)
    if fecha is None:
        ultimo = dwh.consultar('recorrido_ultimo_dia', """
            SELECT max(fecha) AS fecha FROM v_bi_recorridos WHERE placa = %(placa)s""", {'placa': placa})
        fecha = date.fromisoformat(ultimo[0]['fecha'][:10]) if ultimo and ultimo[0]['fecha'] else None
        if fecha is None:
            return {'placa': placa, 'fecha': None, 'aviso': 'Ese vehículo no tiene recorridos GPS registrados.',
                    'resumen': None, 'recorridos': [], 'trazo': []}
    p = {'placa': placa, 'fecha': fecha}
    filas = dwh.consultar('recorrido_dia', """
        SELECT hora, inicio_utc, fin_utc, conductor, zona_origen, zona_destino, distancia_km, duracion_min,
               num_paradas, velocidad_media_kmh, velocidad_max_kmh, ruta_id_odoo, procedencia
        FROM v_bi_recorridos WHERE placa = %(placa)s AND fecha = %(fecha)s ORDER BY inicio_utc""", p)
    rutas = sorted({r['ruta_id_odoo'] for r in filas if r.get('ruta_id_odoo')})
    trazo = []
    if rutas:
        posiciones = dwh.consultar('recorrido_posiciones', """
            SELECT ruta_id_odoo, codigo, gps_time_utc, latitud, longitud, velocidad_kmh
            FROM v_bi_posiciones_ruta WHERE ruta_id_odoo = ANY(%(rutas)s) ORDER BY ruta_id_odoo, orden""",
                                     {'rutas': rutas})
        for ruta in rutas:
            propias = [x for x in posiciones if x['ruta_id_odoo'] == ruta and x['latitud'] is not None]
            if propias:
                trazo.append({'ruta': propias[0]['codigo'] or str(ruta),
                              'puntos': [[round(x['latitud'], 6), round(x['longitud'], 6)]
                                         for x in _muestrear(propias, MAX_PUNTOS_RECORRIDO // len(rutas))]})
    km = sum(float(r['distancia_km'] or 0) for r in filas)
    minutos = sum(float(r['duracion_min'] or 0) for r in filas)
    return {'placa': placa, 'fecha': fecha.isoformat(),
            'resumen': {'recorridos': len(filas), 'km': round(km, 2), 'minutos': round(minutos, 1),
                        'paradas': sum(int(r['num_paradas'] or 0) for r in filas),
                        'velocidad_max_kmh': max((float(r['velocidad_max_kmh'] or 0) for r in filas), default=None),
                        'rutas': len(rutas)},
            'recorridos': filas, 'trazo': trazo}


def puntos_demanda(dwh, f):
    f = resolver(dwh, f)
    p = dict(_params(f), maximo=tablero.MAX_PUNTOS_MAPA)
    from .tablero import CATEGORIA
    return dwh.consultar('mapa_demanda', f"""
        SELECT latitud, longitud, SUM(pedidos) AS pedidos, SUM(unidades) AS unidades, SUM(importe) AS importe
        FROM v_bi_ventas_mapa WHERE {FILTRO} AND {ZONA} AND {CATEGORIA}
        GROUP BY latitud, longitud ORDER BY importe DESC LIMIT %(maximo)s""", p), tablero._rango(f)


def productos_odoo(dwh, skus):
    """producto_sk del DWH → id del producto en Odoo."""
    if not skus:
        return {}
    filas = dwh.consultar('productos_odoo', """
        SELECT producto_sk, producto_id_odoo FROM v_bi_dim_producto WHERE producto_sk = ANY(%(sk)s)""",
                          {'sk': list(skus)})
    return {r['producto_sk']: r['producto_id_odoo'] for r in filas if r.get('producto_id_odoo')}
