"""Reglas de calidad (spec 10.2). Cada check_* recibe un dict ya normalizado y devuelve el motivo de rechazo o None.

Motivos: nulos_obligatorios, coordenadas_invalidas, fechas_incoherentes, velocidad_anomala, distancia_negativa,
importe_invalido, importe_inconsistente, estado_invalido, salto_gps. Los que necesitan ver otros registros los decide
la carga: dispositivo_sin_vehiculo (conoce los vehiculos), relacion_huerfana (una entrega sin cliente o de un pedido
anulado, una parada de una ruta o entrega rechazada) y duplicado (el mismo pedido, cliente o producto dos veces)."""
from datetime import timedelta

from . import normalize as n

MAX_SPEED_KMH = 150.0
# Velocidad implicita entre dos posiciones seguidas del mismo equipo por encima de la cual el punto es un salto
# del GPS (un rebote de la senal), no un movimiento real. Solo cuenta si el salto es de mas de SALTO_MIN_KM.
MAX_SALTO_KMH = 200.0
SALTO_MIN_KM = 1.0
# Tolerancia al comparar el importe de una linea con cantidad x precio (redondeos de Odoo).
TOLERANCIA_IMPORTE = 0.05
# Una lectura de Traccar con fecha posterior a "ahora" mas este margen viene de un reloj mal puesto en el equipo.
MARGEN_FUTURO = timedelta(minutes=5)

MOTIVOS = ("nulos_obligatorios", "coordenadas_invalidas", "fechas_incoherentes", "velocidad_anomala",
           "distancia_negativa", "importe_invalido", "dispositivo_sin_vehiculo", "importe_inconsistente",
           "estado_invalido", "salto_gps", "relacion_huerfana", "duplicado")
# Estados de logistica.entrega (logistica_entregas/models/logistica_entrega.py, ESTADOS).
ESTADOS_ENTREGA = ("pendiente_preparacion", "en_preparacion", "preparado", "asignado", "en_recorrido", "entregado",
                   "no_entregado", "pendiente_reprogramacion", "devuelto_bodega")


def coords_valid(lat, lon):
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        return False
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return False
    return not (lat == 0 and lon == 0)


def _ordenadas(*fechas):
    """True si las fechas presentes estan en orden no decreciente."""
    presentes = [f for f in fechas if f is not None]
    return all(a <= b for a, b in zip(presentes, presentes[1:]))


def _futura(fecha, ahora):
    return ahora is not None and fecha is not None and fecha > ahora + MARGEN_FUTURO


def check_position(p, ahora=None):
    """p: device, time, lat, lon, speed_kmh. Con `ahora`, una fecha futura es fechas_incoherentes."""
    if p.get("device") is None or p.get("time") is None or p.get("lat") is None or p.get("lon") is None:
        return "nulos_obligatorios"
    if _futura(p["time"], ahora):
        return "fechas_incoherentes"
    if not coords_valid(p["lat"], p["lon"]):
        return "coordenadas_invalidas"
    if p.get("speed_kmh") is not None and (p["speed_kmh"] < 0 or p["speed_kmh"] > MAX_SPEED_KMH):
        return "velocidad_anomala"
    return None


def check_trip(t, ahora=None):
    """t: device, inicio, fin, lat_ini/lon_ini, lat_fin/lon_fin, distancia_km, avg_kmh, max_kmh.
    Con `ahora`, un viaje que termina en el futuro es fechas_incoherentes."""
    if t.get("device") is None or t.get("inicio") is None or t.get("fin") is None:
        return "nulos_obligatorios"
    if t["fin"] < t["inicio"] or _futura(t["fin"], ahora):
        return "fechas_incoherentes"
    for a, b in (("lat_ini", "lon_ini"), ("lat_fin", "lon_fin")):
        if (t.get(a) is not None or t.get(b) is not None) and not coords_valid(t.get(a), t.get(b)):
            return "coordenadas_invalidas"
    for k in ("avg_kmh", "max_kmh"):
        if t.get(k) is not None and (t[k] < 0 or t[k] > MAX_SPEED_KMH):
            return "velocidad_anomala"
    if t.get("distancia_km") is not None and t["distancia_km"] < 0:
        return "distancia_negativa"
    return None


def es_salto(anterior, actual):
    """True si `actual` (lat, lon, time) queda a una velocidad imposible de `anterior`: un salto del GPS."""
    if anterior is None:
        return False
    km = n.haversine_km(anterior["lat"], anterior["lon"], actual["lat"], actual["lon"])
    if km <= SALTO_MIN_KM:
        return False
    horas = abs((actual["time"] - anterior["time"]).total_seconds()) / 3600.0
    return horas == 0 or km / horas > MAX_SALTO_KMH


def check_ruta(r):
    """r: id, carga, inicio, fin, km_plan, min_plan."""
    if r.get("id") is None:
        return "nulos_obligatorios"
    if not _ordenadas(r.get("carga"), r.get("inicio"), r.get("fin")):
        return "fechas_incoherentes"
    for k in ("km_plan", "min_plan"):
        if r.get(k) is not None and r[k] < 0:
            return "distancia_negativa"
    return None


def check_parada(p):
    """p: id, ruta_id, llegada, cierre."""
    if p.get("id") is None or p.get("ruta_id") is None:
        return "nulos_obligatorios"
    if not _ordenadas(p.get("llegada"), p.get("cierre")):
        return "fechas_incoherentes"
    return None


def check_entrega(e):
    """e: id, lat, lon, inicio_ruta, completado y, si vienen, estado."""
    if e.get("id") is None:
        return "nulos_obligatorios"
    if e.get("estado") is not None and e["estado"] not in ESTADOS_ENTREGA:
        return "estado_invalido"
    if (e.get("lat") is not None or e.get("lon") is not None) and not coords_valid(e.get("lat"), e.get("lon")):
        return "coordenadas_invalidas"
    if not _ordenadas(e.get("inicio_ruta"), e.get("completado")):
        return "fechas_incoherentes"
    return None


def importe_cuadra(cantidad, precio, subtotal, total):
    """False si el subtotal o el total de la linea supera lo posible para cantidad x precio (con IVA, 15 %): un
    importe inflado (p. ej. una importacion que multiplico mal). Un importe menor se acepta (descuentos)."""
    if cantidad is None or precio is None:
        return True
    tope = cantidad * precio * 1.15
    margen = max(TOLERANCIA_IMPORTE, abs(tope) * 0.01)
    return all(v is None or v <= tope + margen for v in (subtotal, total))


def check_venta(v, ahora=None):
    """v: id, pedido_id, producto_id, cantidad, subtotal y, si vienen, precio, total, fecha, lat, lon.
    Con `ahora`, un pedido con fecha futura es fechas_incoherentes."""
    if v.get("id") is None or v.get("pedido_id") is None or v.get("producto_id") is None:
        return "nulos_obligatorios"
    if v.get("cantidad") is None or v["cantidad"] <= 0:
        return "importe_invalido"
    for k in ("subtotal", "precio", "total"):
        if v.get(k) is not None and v[k] < 0:
            return "importe_invalido"
    if not importe_cuadra(v["cantidad"], v.get("precio"), v.get("subtotal"), v.get("total")):
        return "importe_inconsistente"
    if _futura(v.get("fecha"), ahora):
        return "fechas_incoherentes"
    if (v.get("lat") is not None or v.get("lon") is not None) and not coords_valid(v.get("lat"), v.get("lon")):
        return "coordenadas_invalidas"
    return None
