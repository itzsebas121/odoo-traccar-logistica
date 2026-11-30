"""Reglas de calidad dentro del pipeline: lo que no pasa va a `rechazados` (staging) y no llega al DWH."""
import copy

from conftest import correr, q1, qall


def rechazos(stg_con, **filtro):
    cond = " and ".join("%s='%s'" % kv for kv in filtro.items()) or "true"
    return q1(stg_con, "select count(*) from rechazados where resuelto_utc is null and " + cond)


def test_rechaza_coordenadas_invalidas(stg_con, dwh_con, odoo, traccar):
    traccar.data["positions"][0]["latitude"] = 91
    res = correr(stg_con, dwh_con, "full", odoo, traccar)
    assert rechazos(stg_con, motivo="coordenadas_invalidas", entidad="posicion") == 1
    assert q1(dwh_con, "select count(*) from fact_posicion_gps") == 3
    assert res["rechazados"] == {"coordenadas_invalidas": 1}
    assert q1(dwh_con, "select rechazados->>'coordenadas_invalidas' from etl_ejecucion") == "1"


def test_rechaza_posicion_con_nulos(stg_con, dwh_con, odoo, traccar):
    traccar.data["positions"][0]["latitude"] = None
    traccar.data["positions"][1]["fixTime"] = "2026-11-05T13:35:00.000+00:00"
    del traccar.data["positions"][2]["speed"]            # la velocidad es opcional
    correr(stg_con, dwh_con, "full", odoo, traccar)
    assert rechazos(stg_con, motivo="nulos_obligatorios") == 1
    assert q1(dwh_con, "select count(*) from fact_posicion_gps") == 3
    assert q1(dwh_con, "select count(*) from fact_posicion_gps where velocidad_kmh is null") == 1


def test_posicion_con_desfase_horario_queda_en_utc(stg_con, dwh_con, odoo, traccar):
    """Traccar responde con desfase -05:00: 08:30 local es 13:30 UTC, dentro de la ruta 1."""
    for p, hora in zip(traccar.data["positions"][:3], ("08:30", "08:35", "08:40")):
        p["fixTime"] = "2026-11-05T%s:00.000-05:00" % hora
    traccar.data["trips"][0].update(startTime="2026-11-05T08:30:00.000-05:00", endTime="2026-11-05T09:00:00.000-05:00")
    correr(stg_con, dwh_con, "full", odoo, traccar)
    assert [r[0].isoformat() for r in qall(dwh_con, "select gps_time_utc at time zone 'UTC' from fact_posicion_gps "
                                                    "where fuente_id like 'pos:10:%' order by 1")] == [
        "2026-11-05T13:30:00", "2026-11-05T13:35:00", "2026-11-05T13:40:00"]
    assert q1(dwh_con, "select posiciones_gps from fact_rutas where ruta_id_odoo=1") == 3
    assert q1(dwh_con, "select recorrido_sk from fact_entregas where entrega_id_odoo=1") is not None


def test_rechaza_fechas_incoherentes(stg_con, dwh_con, odoo, traccar):
    bad = copy.deepcopy(traccar.data["trips"][0])
    bad["startTime"], bad["endTime"] = "2026-11-05T16:00:00.000+00:00", "2026-11-05T15:30:00.000+00:00"
    traccar.data["trips"].append(bad)
    correr(stg_con, dwh_con, "full", odoo, traccar)
    assert rechazos(stg_con, motivo="fechas_incoherentes", entidad="recorrido") == 1
    assert q1(dwh_con, "select count(*) from fact_recorridos") == 2


def test_rechaza_velocidad_anomala(stg_con, dwh_con, odoo, traccar):
    traccar.data["positions"][1]["speed"] = 100  # nudos = 185.2 km/h
    correr(stg_con, dwh_con, "full", odoo, traccar)
    assert rechazos(stg_con, motivo="velocidad_anomala") == 1
    assert q1(dwh_con, "select count(*) from fact_posicion_gps where velocidad_kmh > 150") == 0


def test_rechaza_dispositivo_sin_vehiculo(stg_con, dwh_con, odoo, traccar):
    traccar.data["positions"].append({"id": 2001, "deviceId": 99, "fixTime": "2026-11-05T13:31:00.000+00:00",
                                      "latitude": -1.24, "longitude": -78.62, "speed": 1.0})
    correr(stg_con, dwh_con, "full", odoo, traccar)
    assert rechazos(stg_con, motivo="dispositivo_sin_vehiculo", fuente_id="pos:99:2001") == 1
    assert q1(dwh_con, "select count(*) from fact_posicion_gps") == 4


def test_rechazo_de_traccar_se_resuelve_al_cargarse(stg_con, dwh_con, odoo, traccar):
    """El vehiculo 2 todavia no tiene su dispositivo: posiciones y viajes del 11 se rechazan. Cuando se enlaza, la
    corrida completa los carga y sus rechazos quedan resueltos (ya no figuran en el informe ni en el BI)."""
    odoo.data["fleet.vehicle"][1]["traccar_device_id"] = False
    traccar.data["devices"][1]["name"] = "sin placa"
    correr(stg_con, dwh_con, "full", odoo, traccar)
    pendientes = rechazos(stg_con, motivo="dispositivo_sin_vehiculo")
    assert pendientes >= 2                                           # al menos una posicion y un viaje
    odoo.data["fleet.vehicle"][1].update(traccar_device_id=[6, "GPS DEF"], write_date="2026-11-05 16:00:00")
    correr(stg_con, dwh_con, "full", odoo, traccar)
    assert rechazos(stg_con, motivo="dispositivo_sin_vehiculo") == 0
    assert q1(stg_con, "select count(*) from rechazados where resuelto_utc is not null") == pendientes
    assert q1(dwh_con, "select count(*) from fact_recorridos where fuente_id like 'trip:11:%'") == 1


def test_duplicados_por_fuente(stg_con, dwh_con, odoo, traccar):
    traccar.data["positions"].append(copy.deepcopy(traccar.data["positions"][0]))
    traccar.data["trips"].append(copy.deepcopy(traccar.data["trips"][0]))
    odoo.data["logistica.entrega"].append(copy.deepcopy(odoo.data["logistica.entrega"][0]))
    correr(stg_con, dwh_con, "full", odoo, traccar)
    assert q1(dwh_con, "select count(*) from fact_posicion_gps") == 4
    assert q1(dwh_con, "select count(*) from fact_recorridos") == 2
    assert q1(dwh_con, "select count(*) from fact_entregas") == 3
    assert rechazos(stg_con) == 0


def test_rechaza_ruta_con_fechas_incoherentes(stg_con, dwh_con, odoo, traccar):
    odoo.data["logistica.ruta"][0]["finished_at"] = "2026-11-05 13:00:00"  # antes de started_at (13:10)
    correr(stg_con, dwh_con, "full", odoo, traccar)
    assert rechazos(stg_con, entidad="ruta", motivo="fechas_incoherentes") == 1
    assert [r[0] for r in qall(dwh_con, "select ruta_id_odoo from fact_rutas")] == [2]
    assert [r[0] for r in qall(dwh_con, "select parada_id_odoo from fact_paradas")] == [2]
    # sin ventana verificable de su ruta, la entrega 1 se carga pero no se vincula a ningun recorrido
    assert qall(dwh_con, "select recorrido_sk, vehiculo_sk from fact_entregas where entrega_id_odoo=1") == [(None, None)]


def test_rechazo_se_resuelve_cuando_el_dato_se_corrige(stg_con, dwh_con, odoo, traccar):
    odoo.data["logistica.ruta"][0]["finished_at"] = "2026-11-05 13:00:00"
    correr(stg_con, dwh_con, "full", odoo, traccar)
    correr(stg_con, dwh_con, "incremental", odoo, traccar)        # sigue mal: sigue sin resolver, sin duplicarse
    assert rechazos(stg_con, entidad="ruta") == 1
    # sus paradas quedan huerfanas (antes se descartaban sin dejar rastro)
    ruta = odoo.data["logistica.ruta"][0]["id"]
    paradas = sum(1 for p in odoo.data["logistica.ruta.parada"] if p["route_id"][0] == ruta)
    assert rechazos(stg_con, entidad="parada", motivo="relacion_huerfana") == paradas
    assert q1(stg_con, "select count(*) from rechazados") == 1 + paradas
    odoo.data["logistica.ruta"][0].update(finished_at="2026-11-05 14:10:00", write_date="2026-11-05 16:00:00")
    correr(stg_con, dwh_con, "incremental", odoo, traccar)
    assert rechazos(stg_con, entidad="ruta") == 0
    assert rechazos(stg_con, entidad="parada") == 0
    assert q1(stg_con, "select count(*) from rechazados where resuelto_utc is not null") == 1 + paradas
    assert q1(dwh_con, "select count(*) from fact_rutas") == 2
    assert q1(dwh_con, "select recorrido_sk from fact_entregas where entrega_id_odoo=1") is not None


def test_rechaza_entrega_y_parada_incoherentes(stg_con, dwh_con, odoo, traccar):
    odoo.data["logistica.entrega"][1]["latitude"] = 95.0
    odoo.data["logistica.ruta.parada"][0]["actual_arrival_at"] = "2026-11-05 13:45:00"   # llega despues de cerrar
    correr(stg_con, dwh_con, "full", odoo, traccar)
    assert rechazos(stg_con, entidad="entrega", motivo="coordenadas_invalidas", fuente_id="2") == 1
    assert rechazos(stg_con, entidad="parada", motivo="fechas_incoherentes", fuente_id="1") == 1
    # la parada 2 es de la entrega rechazada: queda huerfana
    assert rechazos(stg_con, entidad="parada", motivo="relacion_huerfana", fuente_id="2") == 1
    assert [r[0] for r in qall(dwh_con, "select entrega_id_odoo from fact_entregas order by 1")] == [1, 3]
    assert [r[0] for r in qall(dwh_con, "select parada_id_odoo from fact_paradas order by 1")] == [3]


def test_entrega_sin_coordenadas_se_carga_sin_zona(stg_con, dwh_con, odoo, traccar):
    """Odoo deja 0,0 cuando el destino no tiene punto: no es un error, solo no hay zona."""
    odoo.data["logistica.entrega"][2].update(latitude=0.0, longitude=0.0, partner_id=False)
    res = correr(stg_con, dwh_con, "full", odoo, traccar)
    # sin destinatario: el ETL la completa con el cliente de su pedido (S0003 -> cliente 202)
    cliente = q1(dwh_con, "select sk from dim_cliente where cliente_id_odoo=202")
    assert qall(dwh_con, "select zona_sk, cliente_sk from fact_entregas where entrega_id_odoo=3") == [(None, cliente)]
    assert res["calidad"]["entrega"]["correcciones"] == {"cliente_desde_pedido": 1}
    assert rechazos(stg_con) == 0


def test_rechaza_venta_con_importe_invalido(stg_con, dwh_con, odoo, traccar):
    odoo.data["sale.order.line"][0]["product_uom_qty"] = -2.0
    odoo.data["sale.order.line"][1]["product_id"] = False
    correr(stg_con, dwh_con, "full", odoo, traccar)
    assert rechazos(stg_con, entidad="venta", motivo="importe_invalido", fuente_id="501") == 1
    assert rechazos(stg_con, entidad="venta", motivo="nulos_obligatorios", fuente_id="502") == 1
    assert [r[0] for r in qall(dwh_con, "select linea_id_odoo from fact_ventas order by 1")] == [503, 504]


def test_informe_de_calidad_por_entidad(stg_con, dwh_con, odoo, traccar):
    """Spec 5.4.7: por entidad, registros de entrada, validos, transformados, rechazados y cargados."""
    traccar.data["positions"][0]["latitude"] = 91                          # una invalida
    traccar.data["positions"].append(copy.deepcopy(traccar.data["positions"][1]))   # un duplicado
    res = correr(stg_con, dwh_con, "full", odoo, traccar)
    pos = res["calidad"]["posicion"]
    assert pos == {"entrada": 5, "duplicados": 1, "validos": 3, "rechazados": 1, "transformados": 3, "cargados": 3,
                   "motivos": {"coordenadas_invalidas": 1}}
    for entidad, fila in res["calidad"].items():          # cuadra en todas las entidades
        assert fila["entrada"] == fila["duplicados"] + fila["validos"] + fila["rechazados"], entidad
        assert fila["transformados"] <= fila["validos"], entidad
    guardado = q1(dwh_con, "select calidad->'posicion'->>'rechazados' from etl_ejecucion")
    assert guardado == "1"
    vista = qall(dwh_con, "select entidad, entrada, validos, rechazados, transformados, cargados "
                          "from v_bi_etl_calidad where entidad = 'posicion'")
    assert vista == [("posicion", 5, 3, 1, 3, 3)]
    motivos = qall(dwh_con, "select entidad, motivo, cantidad from v_bi_etl_rechazos_motivo")
    assert motivos == [("posicion", "coordenadas_invalidas", 1)]


# ---------------------------------------------------------------- datos erroneos de seeds/seed_historico.py
def _linea(id_, pedido, producto=(30, "[P1] Producto Uno"), qty=1.0, precio=10.0, subtotal=10.0, total=10.0):
    return {"id": id_, "order_id": [pedido, "S%04d" % pedido], "product_id": list(producto) if producto else False,
            "product_uom_qty": qty, "price_unit": precio, "price_subtotal": subtotal, "price_total": total,
            "display_type": False, "write_date": "2026-11-05 12:30:00"}


def _pedido(id_, partner=(200, "Cliente A"), fecha="2026-11-05 12:25:00", state="sale", lat=-1.2417, lon=-78.6197):
    return {"id": id_, "name": "S%04d" % id_, "partner_id": list(partner), "date_order": fecha, "state": state,
            "amount_total": 10.0, "delivery_latitude": lat, "delivery_longitude": lon,
            "write_date": "2026-11-05 12:30:00"}


def test_rechaza_importe_inconsistente_y_cantidad_cero(stg_con, dwh_con, odoo, traccar):
    odoo.data["sale.order.line"][0].update(price_subtotal=143.0, price_total=164.45)   # 2 x 10 no da 143
    odoo.data["sale.order.line"][2]["product_uom_qty"] = 0.0
    correr(stg_con, dwh_con, "full", odoo, traccar)
    assert rechazos(stg_con, entidad="venta", motivo="importe_inconsistente", fuente_id="501") == 1
    assert rechazos(stg_con, entidad="venta", motivo="importe_invalido", fuente_id="503") == 1
    assert [r[0] for r in qall(dwh_con, "select linea_id_odoo from fact_ventas order by 1")] == [502, 504]


def test_rechaza_venta_con_fecha_futura_o_coordenadas_imposibles(stg_con, dwh_con, odoo, traccar):
    odoo.data["sale.order"][0]["date_order"] = "2099-01-01 10:00:00"
    odoo.data["sale.order"][1].update(delivery_latitude=200.0, delivery_longitude=-500.0)
    correr(stg_con, dwh_con, "full", odoo, traccar)
    assert rechazos(stg_con, entidad="venta", motivo="fechas_incoherentes") == 2       # las dos lineas de S0001
    assert rechazos(stg_con, entidad="venta", motivo="coordenadas_invalidas", fuente_id="503") == 1
    assert [r[0] for r in qall(dwh_con, "select linea_id_odoo from fact_ventas order by 1")] == [504]


def test_pedido_enviado_dos_veces_es_duplicado(stg_con, dwh_con, odoo, traccar):
    otra = (31, "Producto Dos")
    odoo.data["sale.order"].append(_pedido(15, fecha="2026-11-05 12:25:40"))       # 40 s despues de S0001
    odoo.data["sale.order.line"] += [_linea(601, 15, qty=2.0, subtotal=20.0, total=20.0),
                                     _linea(602, 15, producto=otra, precio=12.5, subtotal=12.5, total=12.5)]
    odoo.data["sale.order"].append(_pedido(16, fecha="2026-11-05 18:00:00"))       # mismo contenido, otra hora
    odoo.data["sale.order.line"] += [_linea(603, 16, qty=2.0, subtotal=20.0, total=20.0),
                                     _linea(604, 16, producto=otra, precio=12.5, subtotal=12.5, total=12.5)]
    correr(stg_con, dwh_con, "full", odoo, traccar)
    assert rechazos(stg_con, entidad="venta", motivo="duplicado") == 2
    lineas = {r[0] for r in qall(dwh_con, "select linea_id_odoo from fact_ventas")}
    assert not lineas & {601, 602} and {501, 502, 603, 604} <= lineas


def test_cliente_duplicado_se_rechaza_y_sus_ventas_van_al_original(stg_con, dwh_con, odoo, traccar):
    odoo.data["res.partner"][2].update(delivery_latitude=-1.2417, delivery_longitude=-78.6197)
    odoo.data["res.partner"].append({"id": 203, "name": "  CLIENTE   a ", "city": " ambato ", "is_driver": False,
                                     "delivery_latitude": -1.24172, "delivery_longitude": -78.61968,
                                     "write_date": "2026-11-05 07:00:00"})
    odoo.data["sale.order"].append(_pedido(15, partner=(203, "  CLIENTE   a "), fecha="2026-11-05 16:00:00"))
    odoo.data["sale.order.line"].append(_linea(601, 15))
    res = correr(stg_con, dwh_con, "full", odoo, traccar)
    assert rechazos(stg_con, entidad="cliente", motivo="duplicado", fuente_id="203") == 1
    original = q1(dwh_con, "select sk from dim_cliente where cliente_id_odoo=200")
    assert q1(dwh_con, "select cliente_sk from fact_ventas where linea_id_odoo=601") == original
    assert q1(dwh_con, "select count(*) from dim_cliente where cliente_id_odoo=203") == 0
    assert res["calidad"]["cliente"]["correcciones"]["duplicado_reasignado"] == 1


def test_nombres_sucios_se_normalizan_y_el_vacio_se_reemplaza(stg_con, dwh_con, odoo, traccar):
    odoo.data["res.partner"][2].update(name="  cliente   A ", city=" AMBATO ")
    odoo.data["res.partner"][3]["name"] = False
    odoo.data["sale.order"][1]["partner_id"] = [201, ""]
    res = correr(stg_con, dwh_con, "full", odoo, traccar)
    assert qall(dwh_con, "select nombre, ciudad from dim_cliente where cliente_id_odoo=200") == [("Cliente A", "Ambato")]
    assert q1(dwh_con, "select nombre from dim_cliente where cliente_id_odoo=201") == "Cliente sin nombre #201"
    assert res["calidad"]["cliente"]["correcciones"] == {"texto_normalizado": 1, "nombre_vacio": 1}


def test_producto_duplicado_por_codigo(stg_con, dwh_con, odoo, traccar):
    odoo.data["product.product"].append({"id": 32, "display_name": "[P1]  PRODUCTO UNO ", "default_code": "p1 ",
                                         "categ_id": [1, "All"], "lst_price": 10.0,
                                         "write_date": "2026-11-01 00:00:00"})
    odoo.data["sale.order.line"][2]["product_id"] = [32, "[P1]  PRODUCTO UNO "]
    correr(stg_con, dwh_con, "full", odoo, traccar)
    assert rechazos(stg_con, entidad="producto", motivo="duplicado", fuente_id="32") == 1
    original = q1(dwh_con, "select sk from dim_producto where producto_id_odoo=30")
    assert q1(dwh_con, "select producto_sk from fact_ventas where linea_id_odoo=503") == original


def test_entrega_de_pedido_anulado_y_estado_desconocido(stg_con, dwh_con, odoo, traccar):
    odoo.data["sale.order"][2]["state"] = "cancel"                      # S0003 se anulo: entrega 3 huerfana
    odoo.data["logistica.entrega"][1]["state"] = "extraviado"
    correr(stg_con, dwh_con, "full", odoo, traccar)
    assert rechazos(stg_con, entidad="entrega", motivo="relacion_huerfana", fuente_id="3") == 1
    assert rechazos(stg_con, entidad="entrega", motivo="estado_invalido", fuente_id="2") == 1
    assert [r[0] for r in qall(dwh_con, "select entrega_id_odoo from fact_entregas")] == [1]
    assert rechazos(stg_con, entidad="parada", motivo="relacion_huerfana") == 2      # sus paradas


def test_salto_de_gps(stg_con, dwh_con, odoo, traccar):
    salto = copy.deepcopy(traccar.data["positions"][1])
    salto.update(id=1099, fixTime="2026-11-05T13:36:00.000+00:00", latitude=-1.70, longitude=-78.62)  # ~50 km en 1 min
    traccar.data["positions"].insert(2, salto)
    correr(stg_con, dwh_con, "full", odoo, traccar)
    assert rechazos(stg_con, entidad="posicion", motivo="salto_gps", fuente_id="pos:10:1099") == 1
    assert q1(dwh_con, "select count(*) from fact_posicion_gps") == 4              # el resto sigue
