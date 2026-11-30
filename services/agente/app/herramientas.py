"""Herramientas de solo lectura del asistente del administrador.

Cada herramienta valida su entrada (pydantic), consulta Odoo (en vivo) o el DWH (histórico, demanda, pronóstico,
operación y calidad del ETL) con consultas fijas y devuelve un JSON compacto. El modelo nunca escribe SQL ni elige
modelos/campos: solo parámetros acotados.

Dos herramientas no consultan: `mostrar_grafico` dibuja un gráfico en el chat y `generar_reporte` arma un PDF. Ambas
devuelven un «adjunto» (lo que ve la interfaz) aparte del resultado que recibe el modelo. En el reporte, las tablas y
gráficos salen de volver a ejecutar las herramientas de consulta en el servidor: las cifras nunca las escribe el modelo.
"""
import asyncio
import json
import logging
import time
from dataclasses import dataclass
from datetime import date, datetime, time as hora, timezone
from typing import Annotated, Any, Literal, Optional, Union
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from . import analisis, tablero
from .odoo import ErrorOdoo

_logger = logging.getLogger(__name__)
ZONA_POR_DEFECTO = 'America/Guayaquil'


@dataclass
class Contexto:
    """Lo que necesitan las herramientas en un turno. `dwh`, `reportes` y `usuario` son opcionales."""
    odoo: Any
    dwh: Any = None
    cache: Any = None
    zona: str = ZONA_POR_DEFECTO
    usuario: Optional[dict] = None
    reportes: Any = None


def _contexto(ctx):
    # Compatibilidad: se puede pasar directamente el cliente de Odoo.
    return ctx if isinstance(ctx, Contexto) else Contexto(odoo=ctx)

ESTADOS_VENTA = ['sale', 'done']
ESTADOS_ENTREGA = {
    'pendiente_preparacion': 'Pendiente de preparación', 'en_preparacion': 'En preparación',
    'preparado': 'Preparado', 'asignado': 'Asignado', 'en_recorrido': 'En recorrido',
    'entregado': 'Entregado', 'no_entregado': 'No entregado',
    'pendiente_reprogramacion': 'Pendiente de reprogramación', 'devuelto_bodega': 'Devuelto a bodega',
}
GPS_DESACTUALIZADO_MIN = 5


# ------------------------------------------------------------------ utilidades
def _utc(dia, a_la_hora, zona):
    """Fecha local del usuario + hora → texto UTC como lo guarda Odoo."""
    local = datetime.combine(dia, a_la_hora, tzinfo=ZoneInfo(zona or ZONA_POR_DEFECTO))
    return local.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')


def _rango(campo, desde, hasta, es_fecha_hora=True, zona=ZONA_POR_DEFECTO):
    """Filtro de fechas. Las fechas del usuario son locales; los campos fecha-hora de Odoo están en UTC."""
    dominio = []
    if desde:
        dominio.append((campo, '>=', _utc(desde, hora.min, zona) if es_fecha_hora else str(desde)))
    if hasta:
        dominio.append((campo, '<=', _utc(hasta, hora(23, 59, 59), zona) if es_fecha_hora else str(hasta)))
    return dominio


def _nombre(m2o):
    return m2o[1] if isinstance(m2o, (list, tuple)) and len(m2o) > 1 else None


def _id(m2o):
    return m2o[0] if isinstance(m2o, (list, tuple)) and m2o else None


def _dinero(valor):
    return round(float(valor or 0.0), 2)


async def _totales(odoo, modelo, dominio, sumas, por, minimos=(), maximos=()):
    """Totales de un dominio. Siempre agrupa por un campo y suma en Python: un read_group sin agrupar y sin
    filas hace que Odoo devuelva None, que su XML-RPC no puede enviar (TypeError: cannot marshal None)."""
    campos = [f'{c}:sum' for c in sumas] + [f'min_{c}:min({c})' for c in minimos] + [f'max_{c}:max({c})' for c in maximos]
    grupos = await odoo.read_group(modelo, dominio, campos, [por])
    total = {'__count': sum(g.get('__count', 0) for g in grupos)}
    for c in sumas:
        total[c] = sum(g.get(c) or 0 for g in grupos)
    for c in minimos:
        valores = [g[f'min_{c}'] for g in grupos if g.get(f'min_{c}')]
        total[f'min_{c}'] = min(valores) if valores else None
    for c in maximos:
        valores = [g[f'max_{c}'] for g in grupos if g.get(f'max_{c}')]
        total[f'max_{c}'] = max(valores) if valores else None
    return total


class _Estricto(BaseModel):
    # Igual que additionalProperties=false del esquema: un parámetro desconocido es un error, no se ignora.
    model_config = ConfigDict(extra='forbid')


class _Periodo(_Estricto):
    desde: Optional[date] = Field(None, description='Fecha inicial (AAAA-MM-DD), incluida.')
    hasta: Optional[date] = Field(None, description='Fecha final (AAAA-MM-DD), incluida.')

    @field_validator('hasta')
    @classmethod
    def _orden(cls, hasta, info):
        desde = info.data.get('desde')
        if desde and hasta and hasta < desde:
            raise ValueError('hasta no puede ser anterior a desde')
        return hasta


# ------------------------------------------------------------------ entradas
class EntradaVentasPorCliente(_Periodo):
    top: int = Field(10, ge=1, le=50, description='Cuántos clientes devolver.')
    orden: Literal['monto', 'pedidos'] = Field('monto', description='Ordenar por monto vendido o por número de pedidos.')
    sentido: Literal['mayor', 'menor'] = Field('mayor', description=(
        'mayor: los que más compran (por defecto). menor: los que menos compran ("peor cliente", "quién compra menos").'))


class EntradaDetalleCliente(_Periodo):
    cliente: str = Field(min_length=2, max_length=120, description='Nombre (o parte del nombre) del cliente.')


class EntradaProductos(_Periodo):
    top: int = Field(10, ge=1, le=50)


class EntradaFacturas(_Periodo):
    cliente: Optional[str] = Field(None, max_length=120)
    limite: int = Field(25, ge=1, le=100)


class EntradaVentasPorPeriodo(_Periodo):
    agrupacion: Literal['dia', 'semana', 'mes'] = 'mes'


class EntradaOperacion(_Estricto):
    pass


# ------------------------------------------------------------------ implementaciones
async def ventas_por_cliente(ctx, e: EntradaVentasPorCliente):
    odoo = ctx.odoo
    dominio = [('state', 'in', ESTADOS_VENTA)] + _rango('date_order', e.desde, e.hasta, zona=ctx.zona)
    direccion = 'desc' if e.sentido == 'mayor' else 'asc'
    orden = f'amount_total {direccion}' if e.orden == 'monto' else f'__count {direccion}'
    try:
        grupos = await odoo.read_group('sale.order', dominio, ['amount_total:sum', 'ultima_compra:max(date_order)', 'partner_id'],
                                       ['partner_id'], orden=orden, limit=e.top)
    except ErrorOdoo:
        if e.orden != 'pedidos':
            raise
        # Algunas versiones no ordenan por __count: se ordena en Python.
        grupos = await odoo.read_group('sale.order', dominio, ['amount_total:sum', 'ultima_compra:max(date_order)', 'partner_id'],
                                       ['partner_id'])
        grupos = sorted(grupos, key=lambda g: g.get('__count', 0), reverse=e.sentido == 'mayor')[:e.top]
    total = await _totales(odoo, 'sale.order', dominio, ['amount_total'], 'state')
    total_general = _dinero(total['amount_total'])
    clientes = [{
        'cliente': _nombre(g['partner_id']), 'cliente_id': _id(g['partner_id']),
        'pedidos': g.get('__count', 0), 'total': _dinero(g.get('amount_total')),
        'participacion_pct': round(100 * _dinero(g.get('amount_total')) / total_general, 1) if total_general else 0.0,
        'ultima_compra': g.get('ultima_compra'),
    } for g in grupos]
    resultado = {'criterio': f"ordenado por {e.orden}, de {'mayor a menor' if e.sentido == 'mayor' else 'menor a mayor'}",
                 'periodo': _texto_periodo(e), 'total_vendido_periodo': total_general,
                 'pedidos_periodo': total['__count'], 'clientes': clientes}
    if e.sentido == 'menor':
        resultado['nota'] = ('Solo incluye clientes con al menos un pedido confirmado en el periodo; los que no '
                             'compraron nada no aparecen.')
    return resultado


async def detalle_cliente(ctx, e: EntradaDetalleCliente):
    odoo = ctx.odoo
    candidatos = await odoo.search_read('res.partner', [('name', 'ilike', e.cliente)], ['name'], limit=6)
    if not candidatos:
        return {'encontrado': False, 'mensaje': f'No hay clientes cuyo nombre contenga «{e.cliente}».'}
    if len(candidatos) > 1:
        exacto = [c for c in candidatos if c['name'].strip().lower() == e.cliente.strip().lower()]
        if len(exacto) != 1:
            return {'encontrado': False, 'ambiguo': True,
                    'candidatos': [c['name'] for c in candidatos],
                    'mensaje': 'Hay varios clientes con ese nombre; pide al usuario que elija uno.'}
        candidatos = exacto
    cliente = candidatos[0]
    dominio = [('partner_id', 'child_of', cliente['id']), ('state', 'in', ESTADOS_VENTA)] + \
        _rango('date_order', e.desde, e.hasta, zona=ctx.zona)
    pedidos = await odoo.search_read('sale.order', dominio, ['name', 'date_order', 'amount_total', 'invoice_status'],
                                     limit=20, order='date_order desc')
    r = await _totales(odoo, 'sale.order', dominio, ['amount_total'], 'state',
                       minimos=['date_order'], maximos=['date_order'])
    lineas = await odoo.read_group(
        'sale.order.line',
        [('order_id.partner_id', 'child_of', cliente['id']), ('order_id.state', 'in', ESTADOS_VENTA)]
        + _rango('order_id.date_order', e.desde, e.hasta, zona=ctx.zona),
        ['product_uom_qty:sum', 'price_subtotal:sum', 'product_id'], ['product_id'], orden='price_subtotal desc', limit=15)
    # Montos con signo: las notas de crédito restan.
    f = await _totales(
        odoo, 'account.move', [('partner_id', 'child_of', cliente['id']), ('move_type', 'in', ['out_invoice', 'out_refund']),
                               ('state', '=', 'posted')] + _rango('invoice_date', e.desde, e.hasta, es_fecha_hora=False),
        ['amount_total_signed'], 'move_type')
    return {
        'encontrado': True, 'cliente': cliente['name'], 'periodo': _texto_periodo(e),
        'pedidos_confirmados': r['__count'], 'total_comprado': _dinero(r['amount_total']),
        'ticket_promedio': _dinero(r['amount_total'] / r['__count']) if r['__count'] else 0.0,
        'primera_compra': r['min_date_order'], 'ultima_compra': r['max_date_order'],
        'productos': [{'producto': _nombre(l['product_id']), 'cantidad': round(l.get('product_uom_qty') or 0, 2),
                       'subtotal': _dinero(l.get('price_subtotal'))} for l in lineas],
        'facturas_publicadas': f['__count'], 'facturado_neto': _dinero(f['amount_total_signed']),
        'ultimos_pedidos': [{'pedido': p['name'], 'fecha': p['date_order'], 'total': _dinero(p['amount_total']),
                             'facturacion': p.get('invoice_status')} for p in pedidos],
    }


async def productos_mas_vendidos(ctx, e: EntradaProductos):
    odoo = ctx.odoo
    dominio = [('order_id.state', 'in', ESTADOS_VENTA)] + _rango('order_id.date_order', e.desde, e.hasta, zona=ctx.zona)
    grupos = await odoo.read_group('sale.order.line', dominio, ['product_uom_qty:sum', 'price_subtotal:sum', 'product_id'],
                                   ['product_id'], orden='price_subtotal desc', limit=e.top)
    return {'periodo': _texto_periodo(e), 'productos': [{
        'producto': _nombre(g['product_id']), 'lineas': g.get('__count', 0),
        'cantidad': round(g.get('product_uom_qty') or 0, 2), 'subtotal_sin_impuestos': _dinero(g.get('price_subtotal')),
    } for g in grupos]}


async def facturas(ctx, e: EntradaFacturas):
    """Venta directa: cada pedido se paga y se factura al hacerlo. Una factura sin pagar es una anomalía."""
    odoo = ctx.odoo
    dominio = [('move_type', 'in', ['out_invoice', 'out_refund']), ('state', '=', 'posted')] + \
        _rango('invoice_date', e.desde, e.hasta, es_fecha_hora=False)
    if e.cliente:
        dominio.append(('partner_id.name', 'ilike', e.cliente))
    filas = await odoo.search_read('account.move', dominio, [
        'name', 'partner_id', 'invoice_date', 'amount_total', 'amount_untaxed', 'payment_state', 'move_type',
        'invoice_origin'], limit=e.limite, order='invoice_date desc, id desc')
    t = await _totales(odoo, 'account.move', dominio, ['amount_total_signed', 'amount_untaxed_signed'], 'move_type')
    anomalias = await odoo.search_count('account.move', dominio + [('payment_state', 'in', ['not_paid', 'partial'])])
    return {
        'periodo': _texto_periodo(e), 'cantidad': t['__count'],
        'total_facturado': _dinero(t['amount_total_signed']),
        'total_sin_impuestos': _dinero(t['amount_untaxed_signed']),
        'facturas_sin_pagar_anomalia': anomalias,
        'mostradas': len(filas),
        'facturas': [{
            'numero': f['name'], 'pedido': f.get('invoice_origin') or None, 'cliente': _nombre(f['partner_id']),
            'fecha': f.get('invoice_date') or None, 'total': _dinero(f['amount_total']),
            'sin_impuestos': _dinero(f['amount_untaxed']), 'pagada': f.get('payment_state') in ('paid', 'in_payment'),
            'nota_credito': f.get('move_type') == 'out_refund',
        } for f in filas],
    }


async def ventas_por_periodo(ctx, e: EntradaVentasPorPeriodo):
    odoo = ctx.odoo
    agrupar = {'dia': 'date_order:day', 'semana': 'date_order:week', 'mes': 'date_order:month'}[e.agrupacion]
    dominio = [('state', 'in', ESTADOS_VENTA)] + _rango('date_order', e.desde, e.hasta, zona=ctx.zona)
    # Con la zona horaria del usuario, Odoo agrupa por día/semana/mes local (no UTC).
    grupos = await odoo.read_group('sale.order', dominio, ['amount_total:sum'], [agrupar], orden='date_order asc',
                                   contexto={'tz': ctx.zona})
    return {'agrupacion': e.agrupacion, 'periodo': _texto_periodo(e), 'serie': [{
        'periodo': g.get(agrupar) or g.get('date_order'), 'pedidos': g.get('__count', 0),
        'total': _dinero(g.get('amount_total'))} for g in grupos]}


async def estado_operacion(ctx, _e: EntradaOperacion):
    odoo = ctx.odoo
    entregas = await odoo.read_group('logistica.entrega', [], ['state'], ['state'])
    rutas = await odoo.search_read('logistica.ruta', [('state', 'in', ['planificada', 'carga_confirmada', 'en_recorrido'])],
                                   ['name', 'state', 'vehicle_plate', 'driver_id', 'date'], limit=30, order='date desc')
    dispositivos = await odoo.search_read('traccar.device', [], ['name', 'vehicle_id', 'last_position_time', 'last_speed'],
                                          limit=100)
    ahora = datetime.now(timezone.utc).replace(tzinfo=None)
    vehiculos = []
    for d in dispositivos:
        ultima = d.get('last_position_time')
        minutos = round((ahora - datetime.fromisoformat(ultima)).total_seconds() / 60, 1) if ultima else None
        vehiculos.append({'vehiculo': _nombre(d.get('vehicle_id')) or d['name'], 'dispositivo': d['name'],
                          'ultima_posicion_utc': ultima or None, 'minutos_sin_senal': minutos,
                          'gps_desactualizado': minutos is None or minutos > GPS_DESACTUALIZADO_MIN,
                          'velocidad_kmh': round(d.get('last_speed') or 0, 1)})
    return {
        'entregas_por_estado': [{'estado': ESTADOS_ENTREGA.get(g['state'], g['state']), 'cantidad': g.get('__count', 0)}
                                for g in entregas],
        'rutas_activas': [{'ruta': r['name'], 'estado': r['state'], 'vehiculo': r.get('vehicle_plate'),
                           'conductor': _nombre(r.get('driver_id')), 'fecha': r.get('date')} for r in rutas],
        'vehiculos': vehiculos,
    }


# ------------------------------------------------------------------ DWH (histórico, demanda, pronóstico, operación)
MAX_PRODUCTOS_PRONOSTICO = 40


class _FiltrosDwh(_Periodo):
    procedencia: Optional[Literal['REAL', 'SIMULADO']] = Field(
        None, description='REAL (operación real) o SIMULADO (historial de demostración). Sin valor: ambos.')
    zona: Optional[str] = Field(None, max_length=80, description='Código de zona (ver opciones_filtro).')
    categoria: Optional[str] = Field(None, max_length=80, description='Categoría de producto (ver opciones_filtro).')


class EntradaIndicadores(_FiltrosDwh):
    pass


class EntradaDemanda(_FiltrosDwh):
    pass


class EntradaPronostico(_Estricto):
    zona: Optional[str] = Field(None, max_length=80, description='Código de zona (ver opciones_filtro).')
    categoria: Optional[str] = Field(None, max_length=80)
    producto_sk: Optional[int] = Field(None, ge=1, description='Producto (producto_sk de una consulta anterior) para '
                                                               'ver su serie diaria con rango probable.')


class EntradaOperacionDwh(_Periodo):
    procedencia: Optional[Literal['REAL', 'SIMULADO']] = None
    zona: Optional[str] = Field(None, max_length=80)
    conductor: Optional[str] = Field(None, max_length=80, description='Nombre del conductor (ver opciones_filtro).')


class EntradaCalidad(_Estricto):
    corridas: int = Field(5, ge=1, le=20, description='Cuántas corridas recientes del ETL devolver.')


class EntradaOpciones(_Estricto):
    pass


def _filtros(e, **campos):
    """Entrada pydantic → tablero.Filtros (valida además el rango máximo de un año)."""
    valores = {k: getattr(e, k, None) for k in ('desde', 'hasta', 'procedencia', 'zona', 'categoria', 'conductor')}
    valores.update(campos)
    return tablero.filtros(**{k: (v.isoformat() if isinstance(v, date) else v) for k, v in valores.items()})


async def _seccion(ctx, nombre, f, **extra):
    if ctx.dwh is None:
        raise ValueError('El DWH no está configurado en este servicio; solo hay datos en vivo de Odoo.')
    funcion = tablero.SECCIONES[nombre]

    def calcular():
        return funcion(ctx.dwh, f, **extra)
    if ctx.cache is not None:
        return await asyncio.to_thread(ctx.cache.obtener, (nombre, f.clave(), tuple(sorted(extra.items()))), calcular)
    return await asyncio.to_thread(calcular)


async def indicadores_ventas(ctx, e: EntradaIndicadores):
    r = await _seccion(ctx, 'resumen', _filtros(e))
    # Serie diaria total (sumando procedencias) para que sea compacta.
    por_dia = {}
    for fila in r['serie']:
        d = por_dia.setdefault(fila['fecha'], {'fecha': fila['fecha'], 'pedidos': 0, 'importe': 0.0, 'unidades': 0.0})
        d['pedidos'] += int(fila.get('pedidos') or 0)
        d['importe'] = round(d['importe'] + float(fila.get('importe') or 0), 2)
        d['unidades'] = round(d['unidades'] + float(fila.get('unidades') or 0), 2)
    return {'rango': r['rango'], 'ultimo_dia_con_ventas': r['ultimo_dia'], 'kpi': r['kpi'],
            'pedidos_simulados': r['simulado'], 'serie_diaria': list(por_dia.values()),
            'nota': 'importe = ventas del DWH (líneas de pedido); variaciones: últimos 7 días contra los 7 anteriores.'}


async def demanda_por_zona(ctx, e: EntradaDemanda):
    r = await _seccion(ctx, 'demanda', _filtros(e))
    return {'rango': r['rango'], 'por_categoria': r['categorias'], 'por_zona': r['zonas'],
            'top_productos_por_zona': r['top_por_zona']}


async def pronostico_demanda(ctx, e: EntradaPronostico):
    f = _filtros(e)
    r = await _seccion(ctx, 'pronostico', f)
    detalle = await _seccion(ctx, 'pronostico_detalle', f, producto_sk=e.producto_sk)
    celdas = r.get('celdas') or []
    por_zona, por_producto = {}, {}
    for c in celdas:
        z = por_zona.setdefault(c['zona'], {'zona': c['zona'], 'unidades_7d': 0.0, 'con_margen_7d': 0.0})
        z['unidades_7d'] = round(z['unidades_7d'] + c['unidades'], 2)
        z['con_margen_7d'] = round(z['con_margen_7d'] + c['unidades_con_margen'], 2)
        p = por_producto.setdefault(c['producto_sk'], {'producto_sk': c['producto_sk'], 'producto': c['producto'],
                                                      'categoria': c.get('categoria'), 'unidades_7d': 0.0,
                                                      'con_margen_7d': 0.0, 'vendido_ultima_semana': 0.0,
                                                      'pronostico_ultima_semana': 0.0})
        p['unidades_7d'] = round(p['unidades_7d'] + c['unidades'], 2)
        p['con_margen_7d'] = round(p['con_margen_7d'] + c['unidades_con_margen'], 2)
        p['vendido_ultima_semana'] = round(p['vendido_ultima_semana'] + c['vendido_semana'], 2)
        p['pronostico_ultima_semana'] = round(p['pronostico_ultima_semana'] + c['pronostico_semana'], 2)
    productos = sorted(por_producto.values(), key=lambda x: x['unidades_7d'], reverse=True)
    nombres = {z['codigo']: z['nombre'] for z in r.get('zonas') or []}
    zonas = sorted(por_zona.values(), key=lambda x: x['unidades_7d'], reverse=True)
    for z in zonas:
        z['nombre'] = nombres.get(z['zona'], z['zona'])
    return {
        'horizonte': 'próximos 7 días', 'actualizado_utc': r.get('actualizado_utc'), 'aviso': r.get('aviso'),
        'total_unidades_7d': round(sum(z['unidades_7d'] for z in zonas), 2),
        'por_zona': zonas, 'productos': productos[:MAX_PRODUCTOS_PRONOSTICO],
        'productos_omitidos': max(0, len(productos) - MAX_PRODUCTOS_PRONOSTICO),
        'serie_diaria': detalle['serie'],
        'nota': ('unidades = lo esperado; con_margen = escenario alto (p90). La zona de un pronóstico es aproximada '
                 '(la más cercana a su unidad de ubicación). En serie_diaria, tipo backtest = prueba contra lo real.'),
    }


async def desempeno_operacion(ctx, e: EntradaOperacionDwh):
    r = await _seccion(ctx, 'operacion', _filtros(e))
    por_dia = {}
    for fila in r['por_dia']:
        d = por_dia.setdefault(fila['fecha'], {'fecha': fila['fecha']})
        d[fila['resultado']] = int(fila.get('entregas') or 0)
    return {'rango': r['rango'], 'kpi': r['kpi'], 'entregas_por_dia': list(por_dia.values()),
            'rutas': r['rutas'], 'conductores': r['conductores'],
            'nota': 'km_real y min_real salen del GPS; desviacion_*_pct compara lo real con lo planificado.'}


def _calidad(dwh, corridas):
    ejecuciones = dwh.consultar('asistente_etl_ejecuciones', """
        SELECT lote_id, modo, estado, inicio_utc, fin_utc, segundos, filas_entrada, filas_validas,
               filas_rechazadas, filas_cargadas, omitidos, LEFT(error, 300) AS error
        FROM v_bi_etl_ejecuciones ORDER BY inicio_utc DESC LIMIT %(n)s""", {'n': corridas})
    detalle = []
    if ejecuciones:
        detalle = dwh.consultar('asistente_etl_calidad', """
            SELECT entidad, entrada, duplicados, validos, rechazados, transformados, cargados
            FROM v_bi_etl_calidad WHERE lote_id = %(lote)s ORDER BY entidad""", {'lote': ejecuciones[0]['lote_id']})
    return {'corridas': ejecuciones, 'calidad_ultima_corrida': detalle}


async def calidad_datos(ctx, e: EntradaCalidad):
    if ctx.dwh is None:
        raise ValueError('El DWH no está configurado en este servicio.')
    return await asyncio.to_thread(_calidad, ctx.dwh, e.corridas)


async def opciones_filtro(ctx, _e: EntradaOpciones):
    return await _seccion(ctx, 'opciones', tablero.filtros())


# ------------------------------------------------------------------ gráfico en el chat
class SerieGrafico(_Estricto):
    nombre: str = Field(min_length=1, max_length=60)
    valores: list[Optional[float]] = Field(min_length=1, max_length=200)


class EntradaGrafico(_Estricto):
    tipo: Literal['barras', 'lineas', 'area', 'torta'] = Field(description='torta solo con una serie.')
    titulo: str = Field(min_length=1, max_length=120)
    etiquetas: list[str] = Field(min_length=1, max_length=200, description='Eje X (fechas, zonas, productos…).')
    series: list[SerieGrafico] = Field(min_length=1, max_length=6)
    unidad: Optional[str] = Field(None, max_length=20, description='Unidad de los valores: USD, unidades, km, %…')

    @field_validator('etiquetas')
    @classmethod
    def _etiquetas(cls, etiquetas):
        return [str(x)[:60] for x in etiquetas]

    @model_validator(mode='after')
    def _forma(self):
        for s in self.series:
            if len(s.valores) != len(self.etiquetas):
                raise ValueError(f'la serie «{s.nombre}» tiene {len(s.valores)} valores y hay '
                                 f'{len(self.etiquetas)} etiquetas')
        if self.tipo == 'torta' and len(self.series) != 1:
            raise ValueError('un gráfico de torta lleva una sola serie')
        return self


async def mostrar_grafico(_ctx, e: EntradaGrafico):
    datos = e.model_dump()
    adjunto = {'tipo': 'grafico', 'vista': datos.pop('tipo'), **datos}
    return {'mostrado': True, 'tipo': e.tipo, 'puntos': len(e.etiquetas),
            '_adjunto': adjunto}


# ------------------------------------------------------------------ reporte PDF
class ColumnaReporte(_Estricto):
    clave: str = Field(min_length=1, max_length=60, description='Nombre exacto del campo en el resultado.')
    etiqueta: Optional[str] = Field(None, max_length=60, description='Encabezado a mostrar.')
    formato: Literal['auto', 'texto', 'numero', 'entero', 'dinero', 'porcentaje', 'fecha'] = 'auto'


class SeccionTexto(_Estricto):
    tipo: Literal['texto']
    titulo: Optional[str] = Field(None, max_length=120)
    markdown: str = Field(min_length=1, max_length=8000, description='Análisis, contexto o conclusiones (Markdown).')


class SeccionConsulta(_Estricto):
    tipo: Literal['consulta']
    titulo: str = Field(min_length=1, max_length=120)
    herramienta: str = Field(description='Herramienta de consulta que el servidor vuelve a ejecutar para esta sección.')
    parametros: dict = Field(default_factory=dict, description='Parámetros de esa herramienta.')
    campo: Optional[str] = Field(None, max_length=80, description=(
        'Ruta (con puntos) a la lista u objeto del resultado a mostrar, p. ej. "clientes", "kpi", "por_zona". '
        'Sin valor: la primera lista del resultado.'))
    vista: Literal['tabla', 'kpis', 'barras', 'lineas', 'torta'] = 'tabla'
    columnas: Optional[list[ColumnaReporte]] = Field(None, max_length=10, description='Columnas o indicadores a mostrar.')
    eje_x: Optional[str] = Field(None, max_length=60, description='Gráficos: campo de las etiquetas.')
    eje_y: Optional[list[str]] = Field(None, max_length=4, description='Gráficos: campos numéricos (series).')
    limite: int = Field(50, ge=1, le=200, description='Máximo de filas.')
    nota: Optional[str] = Field(None, max_length=500, description='Texto breve bajo la tabla o el gráfico.')


SeccionReporte = Annotated[Union[SeccionTexto, SeccionConsulta], Field(discriminator='tipo')]


class EntradaReporte(_Estricto):
    titulo: str = Field(min_length=1, max_length=120)
    subtitulo: Optional[str] = Field(None, max_length=200, description='Periodo o alcance, p. ej. "Noviembre 2026".')
    secciones: list[SeccionReporte] = Field(min_length=1, max_length=30)


async def generar_reporte(ctx, e: EntradaReporte):
    from . import reportes  # import diferido: reportlab y matplotlib solo se cargan al generar un PDF
    if ctx.reportes is None:
        raise ValueError('La generación de reportes no está configurada en este servicio.')
    consultas = [s for s in e.secciones if s.tipo == 'consulta']
    for s in consultas:
        if s.herramienta not in REGISTRO or not REGISTRO[s.herramienta].get('consulta', True):
            raise ValueError(f'sección «{s.titulo}»: «{s.herramienta}» no es una herramienta de consulta')
    resultados = await asyncio.gather(*[ejecutar(ctx, s.herramienta, s.parametros) for s in consultas])
    datos_por_seccion = {}
    for s, (ok, contenido, _ms) in zip(consultas, resultados):
        datos = json.loads(contenido)
        if not ok:
            detalle = '; '.join(datos.get('detalle') or []) or datos.get('error', 'error')
            raise ValueError(f'sección «{s.titulo}»: la consulta {s.herramienta} falló ({detalle})')
        datos_por_seccion[id(s)] = datos
    bloques = []
    for s in e.secciones:
        if s.tipo == 'texto':
            bloques.append({'tipo': 'texto', 'titulo': s.titulo, 'markdown': s.markdown})
        else:
            bloques.append(reportes.preparar_consulta(s, datos_por_seccion[id(s)]))
    info = await asyncio.to_thread(ctx.reportes.crear, ctx.usuario or {}, e.titulo, e.subtitulo, bloques, ctx.zona)
    return {'generado': True, 'titulo': e.titulo, 'paginas': info['paginas'], 'secciones': len(bloques),
            'mensaje': 'El PDF ya aparece en el chat con su botón de descarga; no pegues enlaces.',
            '_adjunto': {'tipo': 'archivo', 'formato': 'pdf', **info}}


# ------------------------------------------------------------------ stock, entregas fallidas, recorridos y mapas
class EntradaReposicion(_Estricto):
    zona: Optional[str] = Field(None, max_length=80, description='Código de zona (ver opciones_filtro).')
    categoria: Optional[str] = Field(None, max_length=80)
    top: int = Field(30, ge=1, le=100, description='Cuántos productos devolver (los de mayor riesgo primero).')


class EntradaFallidas(_Periodo):
    procedencia: Optional[Literal['REAL', 'SIMULADO']] = None
    zona: Optional[str] = Field(None, max_length=80)
    conductor: Optional[str] = Field(None, max_length=80)


class EntradaRecorrido(_Estricto):
    placa: str = Field(min_length=2, max_length=20, description='Placa del vehículo.')
    fecha: Optional[date] = Field(None, description='Día (AAAA-MM-DD). Sin valor: el último día con recorridos.')
    mostrar_mapa: bool = Field(True, description='Dibujar el trazo en un mapa en el chat.')


class EntradaMapa(_FiltrosDwh):
    fuente: Literal['demanda', 'pronostico'] = Field(description=(
        'demanda: puntos de venta del periodo (tamaño = importe); pronostico: zonas con lo esperado en 7 días.'))
    titulo: str = Field(min_length=1, max_length=120)


async def _stock_instalado(odoo):
    filas = await odoo.search_read('ir.module.module', [('name', '=', 'stock'), ('state', '=', 'installed')],
                                   ['name'], limit=1)
    return bool(filas)


async def reposicion_stock(ctx, e: EntradaReposicion):
    """Pronóstico de 7 días por producto frente al stock disponible en Odoo (si el inventario está instalado)."""
    pron = await pronostico_demanda(ctx, EntradaPronostico(zona=e.zona, categoria=e.categoria))
    productos = pron['productos']
    hay_stock = await _stock_instalado(ctx.odoo)
    if not hay_stock:
        return {'inventario_disponible': False,
                'mensaje': ('El módulo de Inventario (stock) no está instalado en Odoo, así que no hay existencias '
                            'para comparar. Se muestra solo lo que se espera vender en 7 días; con Inventario '
                            'instalado esta consulta calcula faltantes y días de cobertura.'),
                'actualizado_utc': pron['actualizado_utc'], 'productos': productos[:e.top]}
    ids = await asyncio.to_thread(analisis.productos_odoo, ctx.dwh, [p['producto_sk'] for p in productos])
    existencias = {}
    if ids:
        for fila in await ctx.odoo.search_read('product.product', [('id', 'in', list(set(ids.values())))],
                                               ['qty_available', 'virtual_available'], limit=len(ids)):
            existencias[fila['id']] = fila
    salida = []
    for p in productos:
        stock = existencias.get(ids.get(p['producto_sk']))
        disponible = round(float(stock['qty_available']), 2) if stock else None
        diario = p['unidades_7d'] / 7 if p['unidades_7d'] else 0
        if disponible is None:
            estado = 'sin dato de stock'
        elif disponible < p['unidades_7d']:
            estado = 'se agota en la semana'
        elif disponible < p['con_margen_7d']:
            estado = 'riesgo si la demanda sube'
        else:
            estado = 'cubierto'
        salida.append({**p, 'stock_disponible': disponible,
                       'stock_previsto': round(float(stock['virtual_available']), 2) if stock else None,
                       'dias_cobertura': round(disponible / diario, 1) if disponible is not None and diario else None,
                       'reponer_para_escenario_alto': (round(max(0.0, p['con_margen_7d'] - disponible), 2)
                                                       if disponible is not None else None),
                       'estado': estado})
    orden = {'se agota en la semana': 0, 'riesgo si la demanda sube': 1, 'sin dato de stock': 2, 'cubierto': 3}
    salida.sort(key=lambda x: (orden[x['estado']], x['dias_cobertura'] if x['dias_cobertura'] is not None else 1e9))
    return {'inventario_disponible': True, 'actualizado_utc': pron['actualizado_utc'],
            'resumen': {estado: sum(1 for x in salida if x['estado'] == estado) for estado in orden},
            'productos': salida[:e.top],
            'nota': 'stock_previsto incluye entradas y salidas ya planificadas en Odoo.'}


async def entregas_fallidas(ctx, e: EntradaFallidas):
    if ctx.dwh is None:
        raise ValueError('El DWH no está configurado en este servicio.')
    f = _filtros(e)
    return await asyncio.to_thread(analisis.entregas_fallidas, ctx.dwh, f)


def _mapa_recorrido(datos):
    return {'tipo': 'mapa', 'modo': 'recorrido',
            'titulo': f"Recorrido de {datos['placa']} · {datos['fecha']}",
            'lineas': datos['trazo'], 'puntos': []}


async def recorrido_gps(ctx, e: EntradaRecorrido):
    if ctx.dwh is None:
        raise ValueError('El DWH no está configurado en este servicio.')
    datos = await asyncio.to_thread(analisis.recorrido, ctx.dwh, e.placa, e.fecha)
    adjunto = _mapa_recorrido(datos) if e.mostrar_mapa and datos['trazo'] else None
    resultado = {k: v for k, v in datos.items() if k != 'trazo'}
    resultado['puntos_gps_en_mapa'] = sum(len(t['puntos']) for t in datos['trazo'])
    if adjunto:
        resultado['_adjunto'] = adjunto
    return resultado


async def mostrar_mapa(ctx, e: EntradaMapa):
    if ctx.dwh is None:
        raise ValueError('El DWH no está configurado en este servicio.')
    if e.fuente == 'demanda':
        filas, rango = await asyncio.to_thread(analisis.puntos_demanda, ctx.dwh, _filtros(e))
        puntos = [{'lat': r['latitud'], 'lon': r['longitud'], 'valor': round(float(r['importe'] or 0), 2),
                   'etiqueta': f"{int(r['pedidos'] or 0)} pedidos"} for r in filas if r.get('latitud') is not None]
        unidad, detalle = 'USD', f"{len(puntos)} ubicaciones de venta · {rango['desde']} a {rango['hasta']}"
    else:
        pron = await pronostico_demanda(ctx, EntradaPronostico(zona=e.zona, categoria=e.categoria))
        geo = await _seccion(ctx, 'pronostico', _filtros(e))
        lugar = {z['codigo']: z for z in geo.get('zonas') or []}
        puntos = [{'lat': lugar[z['zona']]['latitud'], 'lon': lugar[z['zona']]['longitud'],
                   'valor': z['unidades_7d'], 'etiqueta': z['nombre']}
                  for z in pron['por_zona'] if z['zona'] in lugar]
        unidad, detalle = 'unidades', 'Unidades esperadas en los próximos 7 días por zona'
    if not puntos:
        return {'mostrado': False, 'mensaje': 'No hay datos con ubicación para ese mapa y filtros.'}
    return {'mostrado': True, 'puntos': len(puntos), 'detalle': detalle,
            '_adjunto': {'tipo': 'mapa', 'modo': 'puntos', 'titulo': e.titulo, 'detalle': detalle,
                         'unidad': unidad, 'puntos': puntos, 'lineas': []}}


# ------------------------------------------------------------------ exportar a Excel o CSV
class HojaExportar(_Estricto):
    titulo: str = Field(min_length=1, max_length=60, description='Nombre de la hoja.')
    herramienta: str = Field(description='Herramienta de consulta que el servidor ejecuta para llenar la hoja.')
    parametros: dict = Field(default_factory=dict)
    campo: Optional[str] = Field(None, max_length=80, description='Ruta a la lista del resultado (p. ej. "clientes").')
    columnas: Optional[list[ColumnaReporte]] = Field(None, max_length=30)


class EntradaExportar(_Estricto):
    titulo: str = Field(min_length=1, max_length=120)
    formato: Literal['xlsx', 'csv'] = Field('xlsx', description='xlsx (Excel, una hoja por tabla) o csv (una tabla).')
    hojas: list[HojaExportar] = Field(min_length=1, max_length=10)

    @model_validator(mode='after')
    def _csv_una_hoja(self):
        if self.formato == 'csv' and len(self.hojas) != 1:
            raise ValueError('un CSV lleva una sola tabla; usa xlsx para varias')
        return self


async def exportar_tabla(ctx, e: EntradaExportar):
    from . import exportar
    if ctx.reportes is None:
        raise ValueError('La exportación de archivos no está configurada en este servicio.')
    for h in e.hojas:
        if h.herramienta not in REGISTRO or not REGISTRO[h.herramienta].get('consulta', True):
            raise ValueError(f'hoja «{h.titulo}»: «{h.herramienta}» no es una herramienta de consulta')
    resultados = await asyncio.gather(*[ejecutar(ctx, h.herramienta, h.parametros) for h in e.hojas])
    tablas = []
    for h, (ok, contenido, _ms) in zip(e.hojas, resultados):
        datos = json.loads(contenido)
        if not ok:
            detalle = '; '.join(datos.get('detalle') or []) or datos.get('error', 'error')
            raise ValueError(f'hoja «{h.titulo}»: la consulta {h.herramienta} falló ({detalle})')
        tablas.append((h.titulo, *exportar.tabla_cruda(datos, h.campo, h.columnas)))
    autor = (ctx.usuario or {}).get('nombre') or 'Administrador'
    if e.formato == 'xlsx':
        contenido = await asyncio.to_thread(exportar.xlsx, tablas, e.titulo, autor)
    else:
        contenido = exportar.csv_bytes(tablas[0][1], tablas[0][3])
    filas = sum(len(t[3]) for t in tablas)
    info = await asyncio.to_thread(ctx.reportes.guardar, ctx.usuario or {}, e.titulo, contenido, e.formato, ctx.zona,
                                   hojas=len(tablas), filas=filas)
    return {'generado': True, 'formato': e.formato, 'hojas': len(tablas), 'filas': filas,
            'mensaje': 'El archivo ya aparece en el chat con su botón de descarga; no pegues enlaces.',
            '_adjunto': {'tipo': 'archivo', **info}}


def _texto_periodo(e):
    if e.desde and e.hasta:
        return f'{e.desde} a {e.hasta}'
    if e.desde:
        return f'desde {e.desde}'
    if e.hasta:
        return f'hasta {e.hasta}'
    return 'todo el historial'


# ------------------------------------------------------------------ registro
_PERIODO = ('Si el usuario no da fechas, no las envíes (se usa todo el historial). Para "este mes", '
            '"el mes pasado", etc., calcula las fechas a partir de la fecha actual indicada en el sistema.')

REGISTRO = {
    'ventas_por_cliente': {
        'etiqueta': 'Ranking de clientes',
        'entrada': EntradaVentasPorCliente, 'funcion': ventas_por_cliente,
        'descripcion': ('Ranking de clientes por ventas confirmadas (pedidos de venta en estado confirmado), con monto, '
                        'número de pedidos, % del total y última compra. Úsala para "mejor cliente", "quién compra '
                        'más", "top clientes". Con sentido=menor: "peor cliente", "quién compra menos". ' + _PERIODO),
    },
    'detalle_cliente': {
        'etiqueta': 'Ficha del cliente',
        'entrada': EntradaDetalleCliente, 'funcion': detalle_cliente,
        'descripcion': ('Consumo de un cliente: total comprado, ticket promedio, primera y última compra, productos que '
                        'más compra, total facturado y sus últimos pedidos. ' + _PERIODO),
    },
    'productos_mas_vendidos': {
        'etiqueta': 'Productos más vendidos',
        'entrada': EntradaProductos, 'funcion': productos_mas_vendidos,
        'descripcion': 'Productos más vendidos por subtotal sin impuestos y cantidad. ' + _PERIODO,
    },
    'facturas': {
        'etiqueta': 'Facturas',
        'entrada': EntradaFacturas, 'funcion': facturas,
        'descripcion': ('Facturas de cliente publicadas (y notas de crédito) con su pedido y total, opcionalmente de '
                        'un cliente. Es venta directa: toda factura se paga al hacer el pedido; si alguna aparece sin '
                        'pagar se informa como anomalía. ' + _PERIODO),
    },
    'ventas_por_periodo': {
        'etiqueta': 'Evolución de ventas',
        'entrada': EntradaVentasPorPeriodo, 'funcion': ventas_por_periodo,
        'descripcion': 'Serie de ventas confirmadas por día, semana o mes, para ver tendencias. ' + _PERIODO,
    },
    'estado_operacion': {
        'etiqueta': 'Estado de la operación',
        'entrada': EntradaOperacion, 'funcion': estado_operacion,
        'descripcion': ('Foto actual de la operación logística: entregas por estado, rutas activas con vehículo y '
                        'conductor, y vehículos con su última señal GPS (marca los desactualizados).'),
    },
    # --- DWH: histórico consolidado por el ETL (ventas por zona y categoría, pronóstico, rutas con GPS, calidad)
    'indicadores_ventas': {
        'etiqueta': 'Indicadores de ventas (DWH)',
        'entrada': EntradaIndicadores, 'funcion': indicadores_ventas,
        'descripcion': ('Indicadores del histórico consolidado (DWH): importe, pedidos, unidades, ticket promedio, '
                        'variación de los últimos 7 días y serie diaria. Admite filtros de zona, categoría y '
                        'procedencia (REAL o SIMULADO). Sin fechas usa los 30 días que terminan en el último día con '
                        'ventas. Máximo un año por consulta.'),
    },
    'demanda_por_zona': {
        'etiqueta': 'Demanda por zona',
        'entrada': EntradaDemanda, 'funcion': demanda_por_zona,
        'descripcion': ('Demanda del histórico (DWH) por zona y por categoría, y los 5 productos más pedidos en cada '
                        'zona. Para "¿dónde se vende más?", "¿qué se pide en cada zona?". Mismos filtros y ventana por '
                        'defecto que indicadores_ventas.'),
    },
    'pronostico_demanda': {
        'etiqueta': 'Pronóstico de demanda',
        'entrada': EntradaPronostico, 'funcion': pronostico_demanda,
        'descripcion': ('Pronóstico del modelo de demanda para los próximos 7 días: total, por zona y por producto '
                        '(esperado y escenario alto), cómo acertó la semana pasada y la serie diaria. Con producto_sk '
                        'da la serie de ese producto con rango probable. Para reposición y planificación.'),
    },
    'desempeno_operacion': {
        'etiqueta': 'Desempeño logístico',
        'entrada': EntradaOperacionDwh, 'funcion': desempeno_operacion,
        'descripcion': ('Desempeño de la operación en un periodo (DWH): entregas hechas, fallidas y pendientes, % a '
                        'tiempo, rutas con km y minutos planificados contra reales (GPS) y km por conductor. Filtros de '
                        'zona y conductor.'),
    },
    'calidad_datos': {
        'etiqueta': 'Calidad de datos (ETL)',
        'entrada': EntradaCalidad, 'funcion': calidad_datos,
        'descripcion': ('Últimas corridas del ETL que carga el DWH (estado, duración, filas cargadas y rechazadas, '
                        'error) y el informe de calidad por entidad de la última corrida. Para "¿están al día los '
                        'datos?" o para explicar cifras raras.'),
    },
    'opciones_filtro': {
        'etiqueta': 'Zonas, categorías y conductores',
        'entrada': EntradaOpciones, 'funcion': opciones_filtro,
        'descripcion': 'Códigos válidos de zona, categorías de producto y conductores para filtrar las consultas del DWH.',
    },
    'reposicion_stock': {
        'etiqueta': 'Stock frente al pronóstico',
        'entrada': EntradaReposicion, 'funcion': reposicion_stock,
        'descripcion': ('Cruza el pronóstico de los próximos 7 días con el stock de Odoo: qué productos se agotan, '
                        'cuáles están en riesgo si la demanda sube, días de cobertura y cuánto reponer. Para "¿qué '
                        'se va a agotar?", "¿qué debo reponer?". Si Odoo no tiene Inventario instalado, lo dice y '
                        'devuelve solo el pronóstico.'),
    },
    'entregas_fallidas': {
        'etiqueta': 'Entregas fallidas',
        'entrada': EntradaFallidas, 'funcion': entregas_fallidas,
        'descripcion': ('Entregas no realizadas en un periodo (DWH): tasa de fallo, motivos más frecuentes, por '
                        'zona, por conductor y las más recientes con su motivo. Filtros de zona y conductor. Sin '
                        'fechas usa los 30 días que terminan en el último día con ventas.'),
    },
    'recorrido_gps': {
        'etiqueta': 'Recorrido GPS',
        'entrada': EntradaRecorrido, 'funcion': recorrido_gps,
        'descripcion': ('Recorridos GPS de un vehículo (por placa) en un día: horarios, km, minutos, paradas, '
                        'velocidades, zonas de origen y destino y rutas; dibuja el trazo en un mapa en el chat. Si '
                        'la placa no existe, el error lista las placas válidas.'),
    },
    # --- Presentación y archivos (las cifras salen del servidor)
    'mostrar_mapa': {
        'etiqueta': 'Mapa', 'consulta': False,
        'entrada': EntradaMapa, 'funcion': mostrar_mapa,
        'descripcion': ('Dibuja un mapa en el chat con datos del DWH: "demanda" (dónde se vendió en el periodo) o '
                        '"pronostico" (lo esperado por zona en 7 días). Úsalo cuando pregunten "¿dónde?" o pidan un '
                        'mapa. Para el trazo de un vehículo usa recorrido_gps.'),
    },
    'exportar_tabla': {
        'etiqueta': 'Exportar a Excel/CSV', 'consulta': False,
        'entrada': EntradaExportar, 'funcion': exportar_tabla,
        'descripcion': ('Genera un archivo Excel (una hoja por tabla) o CSV descargable con los datos completos de '
                        'una o varias consultas: el servidor vuelve a ejecutar cada herramienta indicada. Úsalo '
                        'cuando pidan Excel, CSV, una planilla o "descargar los datos". Usa en campo y columnas los '
                        'nombres exactos de los campos del resultado.'),
    },
    # --- Presentación (no consultan datos)
    'mostrar_grafico': {
        'etiqueta': 'Gráfico', 'consulta': False,
        'entrada': EntradaGrafico, 'funcion': mostrar_grafico,
        'descripcion': ('Dibuja un gráfico en el chat (barras, líneas, área o torta) con datos que YA obtuviste de '
                        'otra herramienta en esta conversación; copia los valores tal cual, sin inventar ni redondear '
                        'de más. Úsalo cuando el usuario pida un gráfico o cuando una tendencia o comparación se '
                        'entienda mejor viéndola. Después comenta brevemente lo que muestra.'),
    },
    'generar_reporte': {
        'etiqueta': 'Reporte PDF', 'consulta': False,
        'entrada': EntradaReporte, 'funcion': generar_reporte,
        'descripcion': ('Genera un reporte en PDF descargable. Úsalo solo cuando el usuario pida un reporte, informe, '
                        'PDF o documento. Secciones: "texto" (tu análisis en Markdown: resumen ejecutivo, hallazgos, '
                        'recomendaciones; sin cifras que no salgan de las consultas) y "consulta" (el servidor vuelve '
                        'a ejecutar la herramienta indicada con sus parámetros y muestra el resultado como tabla, '
                        'kpis, barras, líneas o torta). Antes de generarlo, ejecuta esas consultas para conocer los '
                        'nombres exactos de los campos y usa esos nombres en campo, columnas, eje_x y eje_y. Si falla, '
                        'el error dice qué corregir: corrige y vuelve a intentarlo.'),
    },
}


def _ajustar_esquema(nodo):
    """Limpia el esquema de pydantic para la API: sin títulos, sin claves extra y uniones como anyOf."""
    if isinstance(nodo, dict):
        nodo.pop('title', None)
        nodo.pop('discriminator', None)
        if 'oneOf' in nodo:
            nodo['anyOf'] = nodo.pop('oneOf')
        if nodo.get('type') == 'object' and 'properties' in nodo:
            nodo['additionalProperties'] = False
        for clave, valor in list(nodo.items()):
            # `parametros` del reporte es un objeto libre (depende de la herramienta): no se cierra.
            if clave == 'properties':
                for nombre, propiedad in valor.items():
                    if nombre != 'parametros':
                        _ajustar_esquema(propiedad)
            else:
                _ajustar_esquema(valor)
    elif isinstance(nodo, list):
        for valor in nodo:
            _ajustar_esquema(valor)
    return nodo


def definiciones():
    """Herramientas en el formato de la API, en orden fijo (estable para el caché de prompts)."""
    salida = []
    for nombre, h in REGISTRO.items():
        esquema = _ajustar_esquema(h['entrada'].model_json_schema())
        esquema['additionalProperties'] = False
        # Formato de la Responses API de OpenAI. strict=False: hay parámetros opcionales con valor por defecto;
        # la validación la hace pydantic en `ejecutar`.
        salida.append({'type': 'function', 'name': nombre, 'description': h['descripcion'],
                       'parameters': esquema, 'strict': False})
    return salida


async def ejecutar(ctx, nombre, entrada, adjuntos=None):
    """Devuelve (ok, contenido_json, ms). Nunca lanza: los errores vuelven como resultado de error.

    Si la herramienta produce algo para la interfaz (gráfico o archivo), se agrega a `adjuntos` y no va al modelo.
    """
    ctx = _contexto(ctx)
    inicio = time.monotonic()
    h = REGISTRO.get(nombre)
    if not h:
        return False, json.dumps({'error': f'herramienta desconocida: {nombre}'}), 0
    try:
        if not isinstance(entrada, dict):
            raise ValueError('la entrada debe ser un objeto JSON')
        datos = h['entrada'].model_validate(entrada)
        resultado = await h['funcion'](ctx, datos)
        adjunto = resultado.pop('_adjunto', None) if isinstance(resultado, dict) else None
        if adjunto is not None and adjuntos is not None:
            adjuntos.append(adjunto)
        ok = True
    except ValidationError as exc:
        resultado = {'error': 'parametros_invalidos',
                     'detalle': [f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in exc.errors()]}
        ok = False
    except tablero.SinDwh as exc:
        _logger.warning('herramienta_sin_dwh nombre=%s detalle=%s', nombre, exc)
        resultado = {'error': 'El histórico (DWH) no está disponible ahora. Puedes responder con los datos en vivo '
                              'de Odoo o pedir al usuario que lo intente más tarde.'}
        ok = False
    except (ErrorOdoo, ValueError) as exc:
        resultado = {'error': str(exc)}
        ok = False
    except Exception:  # noqa: BLE001 - un fallo inesperado de una herramienta no corta el turno
        _logger.exception('herramienta_error_inesperado nombre=%s', nombre)
        resultado = {'error': 'error interno al ejecutar la herramienta'}
        ok = False
    ms = int((time.monotonic() - inicio) * 1000)
    return ok, json.dumps(resultado, ensure_ascii=False, default=str), ms
