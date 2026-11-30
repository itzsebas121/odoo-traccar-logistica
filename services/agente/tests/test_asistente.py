"""Asistente: herramientas del DWH, gráficos en el chat, reportes PDF y recorte del historial."""
import json

import pytest
from fastapi.testclient import TestClient

from app import agente, herramientas, main, reportes, tablero
from app.config import cargar
from app.conversaciones import Almacen

from .conftest import IAFalsa, OdooFalso, bloque_herramienta, bloque_texto, mensaje
from .test_tablero import RESPUESTAS, DwhFalso

CSRF = {'X-Agente': '1'}
USUARIO = {'uid': 2, 'nombre': 'Administrador', 'login': 'admin@x'}


@pytest.fixture
def ctx(odoo, tmp_path):
    respuestas = dict(RESPUESTAS)
    respuestas['asistente_etl_ejecuciones'] = [
        {'lote_id': 'L2', 'modo': 'incremental', 'estado': 'ok', 'inicio_utc': '2026-11-28T08:00:00+00:00',
         'fin_utc': '2026-11-28T08:01:00+00:00', 'segundos': 60.0, 'filas_entrada': 100, 'filas_validas': 98,
         'filas_rechazadas': 2, 'filas_cargadas': 98, 'omitidos': 0, 'error': None}]
    respuestas['asistente_etl_calidad'] = [
        {'entidad': 'venta', 'entrada': 50, 'duplicados': 0, 'validos': 49, 'rechazados': 1, 'transformados': 49,
         'cargados': 49}]
    return herramientas.Contexto(odoo=odoo, dwh=DwhFalso(respuestas), usuario=USUARIO,
                                 reportes=reportes.Almacen(tmp_path))


async def _ejecutar(ctx, nombre, entrada, adjuntos=None):
    ok, contenido, _ms = await herramientas.ejecutar(ctx, nombre, entrada, adjuntos=adjuntos)
    return ok, json.loads(contenido)


# ------------------------------------------------------------------ herramientas del DWH
async def test_indicadores_ventas_usa_filtros_y_resume(ctx):
    ok, datos = await _ejecutar(ctx, 'indicadores_ventas', {'desde': '2026-11-01', 'hasta': '2026-11-16',
                                                            'zona': 'centro', 'procedencia': 'REAL'})
    assert ok, datos
    assert datos['kpi']['importe'] == 600.0 and datos['kpi']['ticket'] == 30.0
    assert datos['serie_diaria'] == [{'fecha': '2026-11-15', 'pedidos': 3, 'importe': 90.0, 'unidades': 7.0}]
    nombre, params = next(x for x in ctx.dwh.llamadas if x[0] == 'resumen_total')
    assert params['zona'] == 'centro' and params['proc'] == 'REAL' and str(params['desde']) == '2026-11-01'


async def test_pronostico_agrega_por_zona_y_producto(ctx):
    ok, datos = await _ejecutar(ctx, 'pronostico_demanda', {})
    assert ok, datos
    assert datos['total_unidades_7d'] == 18.0
    assert datos['por_zona'][0] == {'zona': 'centro', 'unidades_7d': 15.0, 'con_margen_7d': 18.0, 'nombre': 'Centro'}
    arroz = datos['productos'][0]
    assert arroz['producto_sk'] == 1 and arroz['unidades_7d'] == 12.0 and arroz['vendido_ultima_semana'] == 11.0
    assert [p['tipo'] for p in datos['serie_diaria']][-1] == 'pronostico'


async def test_operacion_calidad_y_opciones(ctx):
    ok, datos = await _ejecutar(ctx, 'desempeno_operacion', {'conductor': 'Carlos'})
    assert ok and datos['kpi']['entregas'] == 10 and datos['entregas_por_dia'] == [{'fecha': '2026-11-15',
                                                                                    'entregado': 7}]
    ok, datos = await _ejecutar(ctx, 'calidad_datos', {'corridas': 3})
    assert ok and datos['corridas'][0]['lote_id'] == 'L2' and datos['calidad_ultima_corrida'][0]['rechazados'] == 1
    ok, datos = await _ejecutar(ctx, 'opciones_filtro', {})
    assert ok and datos['conductores'] == ['Carlos', 'Luis']


async def test_sin_dwh_o_dwh_caido_vuelve_como_error(odoo):
    ok, datos = await _ejecutar(herramientas.Contexto(odoo=odoo), 'indicadores_ventas', {})
    assert not ok and 'DWH' in datos['error']
    caido = herramientas.Contexto(odoo=odoo, dwh=DwhFalso(error=tablero.SinDwh('sin conexión')))
    ok, datos = await _ejecutar(caido, 'demanda_por_zona', {})
    assert not ok and 'no está disponible' in datos['error']


async def test_rango_mayor_a_un_anio_se_rechaza(ctx):
    ok, datos = await _ejecutar(ctx, 'indicadores_ventas', {'desde': '2024-01-01', 'hasta': '2026-01-01'})
    assert not ok and 'año' in datos['error']


def test_esquemas_para_la_api():
    definiciones = {d['name']: d for d in herramientas.definiciones()}
    assert {'indicadores_ventas', 'pronostico_demanda', 'mostrar_grafico', 'generar_reporte'} <= set(definiciones)
    texto = json.dumps(definiciones['generar_reporte']['parameters'])
    assert 'oneOf' not in texto and 'discriminator' not in texto and 'anyOf' in texto


# ------------------------------------------------------------------ gráfico
async def test_grafico_produce_adjunto_y_no_lo_manda_al_modelo(ctx):
    adjuntos = []
    ok, datos = await _ejecutar(ctx, 'mostrar_grafico', {
        'tipo': 'barras', 'titulo': 'Ventas por zona', 'etiquetas': ['Centro', 'Atocha'],
        'series': [{'nombre': 'Importe', 'valores': [40.0, 9.5]}], 'unidad': 'USD'}, adjuntos)
    assert ok and datos == {'mostrado': True, 'tipo': 'barras', 'puntos': 2}
    assert adjuntos[0]['tipo'] == 'grafico' and adjuntos[0]['series'][0]['valores'] == [40.0, 9.5]


async def test_grafico_con_series_desparejas_es_error(ctx):
    ok, datos = await _ejecutar(ctx, 'mostrar_grafico', {
        'tipo': 'lineas', 'titulo': 'x', 'etiquetas': ['a', 'b', 'c'], 'series': [{'nombre': 's', 'valores': [1]}]})
    assert not ok and datos['error'] == 'parametros_invalidos'


async def test_turno_con_grafico_emite_evento_y_bloque(odoo):
    entrada = {'tipo': 'torta', 'titulo': 'Participación', 'etiquetas': ['A', 'B'],
               'series': [{'nombre': 'Pedidos', 'valores': [3, 1]}]}
    ia = IAFalsa([mensaje([bloque_herramienta('g1', 'mostrar_grafico', entrada)]),
                  mensaje([bloque_texto('A concentra el 75 %.')])])
    conversacion = Almacen().crear(2, 'gráfico')
    eventos = [e async for e in agente.ejecutar_turno(ia, odoo, cargar(), conversacion, 'gráfico')]
    assert [e['evento'] for e in eventos].count('grafico') == 1
    assert any(b['tipo'] == 'grafico' for b in conversacion.vista[-1]['bloques'])
    salida = json.loads(conversacion.historial[2]['output'])
    assert '_adjunto' not in salida


# ------------------------------------------------------------------ reporte PDF
def _reporte(**cambios):
    entrada = {'titulo': 'Reporte de noviembre', 'subtitulo': 'Noviembre 2026', 'secciones': [
        {'tipo': 'texto', 'titulo': 'Resumen', 'markdown': 'Las ventas **subieron**.\n\n- Centro lidera'},
        {'tipo': 'consulta', 'titulo': 'Indicadores', 'herramienta': 'indicadores_ventas',
         'parametros': {'desde': '2026-11-01', 'hasta': '2026-11-16'}, 'campo': 'kpi', 'vista': 'kpis',
         'columnas': [{'clave': 'importe', 'etiqueta': 'Ventas'}, {'clave': 'pedidos'}]},
        {'tipo': 'consulta', 'titulo': 'Demanda por zona', 'herramienta': 'demanda_por_zona', 'campo': 'por_zona'},
        {'tipo': 'consulta', 'titulo': 'Importe por zona', 'herramienta': 'demanda_por_zona', 'campo': 'por_zona',
         'vista': 'barras', 'eje_x': 'nombre', 'eje_y': ['importe']},
    ]}
    entrada.update(cambios)
    return entrada


async def test_reporte_reejecuta_consultas_y_genera_pdf(ctx):
    adjuntos = []
    ok, datos = await _ejecutar(ctx, 'generar_reporte', _reporte(), adjuntos)
    assert ok, datos
    assert datos['generado'] and datos['paginas'] >= 1 and '_adjunto' not in datos
    archivo = adjuntos[0]
    assert archivo['tipo'] == 'archivo' and archivo['nombre'] == 'reporte-de-noviembre-' + archivo['nombre'][-14:]
    ruta, info = ctx.reportes.obtener(2, archivo['id'])
    assert ruta.read_bytes().startswith(b'%PDF') and info['paginas'] == datos['paginas']
    # las cifras salen del DWH: se consultó de nuevo
    assert any(n == 'resumen_total' for n, _ in ctx.dwh.llamadas)
    assert ctx.reportes.obtener(99, archivo['id']) is None


async def test_reporte_con_campo_inexistente_dice_que_corregir(ctx):
    entrada = _reporte(secciones=[{'tipo': 'consulta', 'titulo': 'X', 'herramienta': 'demanda_por_zona',
                                   'campo': 'zonas'}])
    ok, datos = await _ejecutar(ctx, 'generar_reporte', entrada)
    assert not ok and 'por_zona' in datos['error']


async def test_reporte_no_puede_anidar_presentacion_ni_herramientas_raras(ctx):
    for nombre in ('generar_reporte', 'mostrar_grafico', 'borrar_todo'):
        entrada = _reporte(secciones=[{'tipo': 'consulta', 'titulo': 'X', 'herramienta': nombre}])
        ok, datos = await _ejecutar(ctx, 'generar_reporte', entrada)
        assert not ok and 'no es una herramienta de consulta' in datos['error']


async def test_reporte_con_consulta_fallida_lo_informa(ctx):
    entrada = _reporte(secciones=[{'tipo': 'consulta', 'titulo': 'X', 'herramienta': 'indicadores_ventas',
                                   'parametros': {'zona_mal': 'x'}}])
    ok, datos = await _ejecutar(ctx, 'generar_reporte', entrada)
    assert not ok and 'indicadores_ventas falló' in datos['error']


def test_markdown_basico():
    bloques = reportes.markdown_a_bloques('# T\nUno\ndos\n\n- a\n1. b\n\n| x | y |\n|---|---|\n| 1 | 2 |')
    assert bloques == [('h1', 'T'), ('parrafo', 'Uno dos'), ('vineta', 'a'), ('numero', ('1', 'b')),
                       ('tabla', [['x', 'y'], ['1', '2']])]
    assert reportes._en_linea('**a** <b>') == '<b>a</b> &lt;b&gt;'


def test_formatos():
    assert reportes.formatear(1234.5, 'dinero') == '$ 1,234.50'
    assert reportes.formatear(12.34, 'porcentaje') == '12.3 %'
    assert reportes.formatear(None, 'numero') == '—'
    assert reportes._formato_auto('variacion_importe_7d', [3.2]) == 'porcentaje'
    assert reportes._formato_auto('pedidos', [3]) == 'entero'


def test_descarga_solo_para_su_duenio(monkeypatch, tmp_path):
    almacen = reportes.Almacen(tmp_path)
    info = almacen.crear(USUARIO, 'Prueba', None, [{'tipo': 'texto', 'titulo': None, 'markdown': 'Hola'}],
                         'America/Guayaquil')
    monkeypatch.setattr(main, 'odoo', OdooFalso())
    monkeypatch.setattr(main, 'almacen', Almacen())
    monkeypatch.setattr(main, 'almacen_reportes', almacen)
    monkeypatch.setattr(main, 'limite_login', main.Limitador(100, 60))
    cliente = TestClient(main.app)
    assert cliente.get(info['url']).status_code == 401
    assert cliente.post('/api/login', json={'login': 'admin@x', 'clave': 'buena'}, headers=CSRF).status_code == 200
    r = cliente.get(info['url'])
    assert r.status_code == 200 and r.content.startswith(b'%PDF')
    assert 'prueba-' in r.headers['content-disposition']
    assert cliente.get('/api/reportes/' + 'x' * 24).status_code == 404
    assert cliente.get('/api/reportes/../../etc').status_code == 404


# ------------------------------------------------------------------ historial
def test_recorte_del_historial_vacia_lo_antiguo_y_conserva_el_turno_actual():
    grande = 'x' * 1000
    historial = [{'role': 'user', 'content': 'a'},
                 {'type': 'function_call', 'call_id': 'c1', 'name': 'facturas', 'arguments': '{}'},
                 {'type': 'function_call_output', 'call_id': 'c1', 'output': grande},
                 {'role': 'user', 'content': 'b'},
                 {'type': 'function_call_output', 'call_id': 'c2', 'output': grande}]
    recortado = agente.recortar_historial(historial, limite=1500)
    assert recortado[2]['output'] == agente.RESULTADO_RECORTADO
    assert recortado[4]['output'] == grande
    assert historial[2]['output'] == grande  # el original no se toca
    assert agente.recortar_historial(historial, limite=10_000) is historial


# ------------------------------------------------------------------ conversaciones en PostgreSQL
def test_conversaciones_sobreviven_a_un_reinicio():
    import os
    import uuid
    dsn = os.environ.get('DWH_ADMIN_DSN')
    if not dsn:
        pytest.skip('DWH_ADMIN_DSN no definido: pruebas de base de datos omitidas')
    import psycopg
    from psycopg.conninfo import conninfo_to_dict

    from app.conversaciones import AlmacenPg
    nombre = 'agente_conv_' + uuid.uuid4().hex[:8]
    with psycopg.connect(dsn, autocommit=True) as adm:
        adm.execute('CREATE DATABASE %s' % nombre)
    try:
        params = dict(conninfo_to_dict(dsn), dbname=nombre)
        uno = AlmacenPg(params)
        c = uno.crear(2, '¿Quién es el mejor cliente?')
        c.historial.append({'role': 'user', 'content': 'hola'})
        c.vista.append({'rol': 'asistente', 'bloques': [{'tipo': 'grafico', 'vista': 'barras'}]})
        c.tocar()
        uno.guardar(c)
        dos = AlmacenPg(params)                       # «reinicio»: memoria vacía
        assert dos.listar(2)[0]['id'] == c.id and dos.listar(7) == []
        leida = dos.obtener(2, c.id)
        assert leida.historial == c.historial and leida.vista == c.vista
        assert dos.obtener(7, c.id) is None           # ajena = inexistente
        assert dos.borrar(2, c.id) and AlmacenPg(params).obtener(2, c.id) is None
    finally:
        with psycopg.connect(dsn, autocommit=True) as adm:
            adm.execute('DROP DATABASE IF EXISTS %s WITH (FORCE)' % nombre)
