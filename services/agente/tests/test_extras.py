"""Stock vs pronóstico, entregas fallidas, recorrido GPS, mapas, exportación, gasto/auditoría y regenerar."""
import io
import json

import pytest
from fastapi.testclient import TestClient

from app import herramientas, main, registro as registro_mod, reportes
from app.conversaciones import Almacen

from .conftest import IAFalsa, OdooFalso, bloque_texto, mensaje
from .test_tablero import RESPUESTAS, DwhFalso

CSRF = {'X-Agente': '1'}
USUARIO = {'uid': 2, 'nombre': 'Administrador', 'login': 'admin@x'}
ZONA = 'America/Guayaquil'

EXTRA = {
    'fallidas_total': [{'entregas': 20, 'fallidas': 4, 'entregadas': 16, 'con_reintentos': 2}],
    'fallidas_motivo': [{'motivo': 'Cliente ausente', 'fallidas': 3}, {'motivo': '(sin motivo)', 'fallidas': 1}],
    'fallidas_zona': [{'zona': 'centro', 'entregas': 12, 'fallidas': 3, 'tasa_fallo_pct': 25.0}],
    'fallidas_conductor': [{'conductor': 'Carlos', 'entregas': 10, 'fallidas': 3, 'tasa_fallo_pct': 30.0}],
    'fallidas_recientes': [{'fecha': '2026-11-15', 'cliente': 'Tienda A', 'zona': 'centro', 'conductor': 'Carlos',
                            'placa': 'PBA-1234', 'motivo': 'Cliente ausente', 'intentos': 2,
                            'procedencia': 'SIMULADO'}],
    'vehiculos_placas': [{'placa': 'PBA-1234'}, {'placa': 'HBC-0099'}],
    'recorrido_ultimo_dia': [{'fecha': '2026-11-15'}],
    'recorrido_dia': [{'hora': 8, 'inicio_utc': '2026-11-15T13:00:00+00:00', 'fin_utc': '2026-11-15T14:00:00+00:00',
                       'conductor': 'Carlos', 'zona_origen': 'centro', 'zona_destino': 'atocha',
                       'distancia_km': 12.5, 'duracion_min': 60.0, 'num_paradas': 3, 'velocidad_media_kmh': 20.0,
                       'velocidad_max_kmh': 55.0, 'ruta_id_odoo': 7, 'procedencia': 'REAL'}],
    'recorrido_posiciones': [{'ruta_id_odoo': 7, 'codigo': 'R-007', 'gps_time_utc': f'2026-11-15T13:{i:02d}:00',
                              'latitud': -1.24 + i / 1000, 'longitud': -78.62, 'velocidad_kmh': 30.0}
                             for i in range(50)],
    'productos_odoo': [{'producto_sk': 1, 'producto_id_odoo': 101}, {'producto_sk': 2, 'producto_id_odoo': 102}],
    'mapa_demanda': [{'latitud': -1.241, 'longitud': -78.62, 'pedidos': 2, 'unidades': 3.0, 'importe': 10.0}],
}


@pytest.fixture
def ctx(odoo, tmp_path):
    return herramientas.Contexto(odoo=odoo, dwh=DwhFalso({**RESPUESTAS, **EXTRA}), usuario=USUARIO,
                                 reportes=reportes.Almacen(tmp_path))


async def _ejecutar(ctx, nombre, entrada, adjuntos=None):
    ok, contenido, _ms = await herramientas.ejecutar(ctx, nombre, entrada, adjuntos=adjuntos)
    return ok, json.loads(contenido)


# ------------------------------------------------------------------ stock vs pronóstico
async def test_stock_sin_inventario_instalado_lo_dice(ctx):
    ok, datos = await _ejecutar(ctx, 'reposicion_stock', {})
    assert ok, datos
    assert datos['inventario_disponible'] is False and 'Inventario' in datos['mensaje']
    assert datos['productos'][0]['producto_sk'] == 1


async def test_stock_con_inventario_calcula_faltantes(ctx):
    ctx.odoo.search_read_respuestas['ir.module.module'] = [{'name': 'stock'}]
    ctx.odoo.search_read_respuestas['product.product'] = [
        {'id': 101, 'qty_available': 5.0, 'virtual_available': 8.0},      # arroz: 12 esperadas en 7 días
        {'id': 102, 'qty_available': 100.0, 'virtual_available': 100.0}]  # azúcar: sobra
    ok, datos = await _ejecutar(ctx, 'reposicion_stock', {})
    assert ok, datos
    arroz = datos['productos'][0]
    assert arroz['producto_sk'] == 1 and arroz['estado'] == 'se agota en la semana'
    assert arroz['stock_disponible'] == 5.0 and arroz['dias_cobertura'] == round(5 / (12 / 7), 1)
    assert datos['productos'][-1]['estado'] == 'cubierto'
    assert datos['resumen']['se agota en la semana'] == 1


# ------------------------------------------------------------------ entregas fallidas
async def test_entregas_fallidas_por_motivo_zona_y_conductor(ctx):
    ok, datos = await _ejecutar(ctx, 'entregas_fallidas', {'conductor': 'Carlos'})
    assert ok, datos
    assert datos['resumen'] == {'entregas': 20, 'fallidas': 4, 'entregadas': 16, 'con_reintentos': 2,
                                'tasa_fallo_pct': 20.0}
    assert datos['por_motivo'][0]['motivo'] == 'Cliente ausente'
    assert datos['por_conductor'][0]['tasa_fallo_pct'] == 30.0
    _n, params = next(x for x in ctx.dwh.llamadas if x[0] == 'fallidas_total')
    assert params['conductor'] == 'Carlos'


# ------------------------------------------------------------------ recorrido GPS y mapas
async def test_recorrido_gps_normaliza_la_placa_y_dibuja_el_trazo(ctx):
    adjuntos = []
    ok, datos = await _ejecutar(ctx, 'recorrido_gps', {'placa': 'pba 1234'}, adjuntos)
    assert ok, datos
    assert datos['placa'] == 'PBA-1234' and datos['fecha'] == '2026-11-15'
    assert datos['resumen']['km'] == 12.5 and datos['puntos_gps_en_mapa'] == 50
    assert 'trazo' not in datos and '_adjunto' not in datos
    assert adjuntos[0]['tipo'] == 'mapa' and adjuntos[0]['modo'] == 'recorrido'
    assert adjuntos[0]['lineas'][0]['ruta'] == 'R-007'


async def test_recorrido_con_placa_desconocida_lista_las_validas(ctx):
    ok, datos = await _ejecutar(ctx, 'recorrido_gps', {'placa': 'XXX-1'})
    assert not ok and 'PBA-1234' in datos['error']


async def test_mapa_de_demanda_y_de_pronostico(ctx):
    adjuntos = []
    ok, datos = await _ejecutar(ctx, 'mostrar_mapa', {'fuente': 'demanda', 'titulo': 'Ventas'}, adjuntos)
    assert ok and datos['mostrado'] and adjuntos[0]['puntos'][0]['valor'] == 10.0
    adjuntos = []
    ok, datos = await _ejecutar(ctx, 'mostrar_mapa', {'fuente': 'pronostico', 'titulo': 'Pronóstico'}, adjuntos)
    assert ok, datos
    assert {p['etiqueta'] for p in adjuntos[0]['puntos']} == {'Centro', 'Atocha'}


# ------------------------------------------------------------------ exportar
async def test_exportar_excel_con_dos_hojas(ctx):
    import openpyxl
    adjuntos = []
    ok, datos = await _ejecutar(ctx, 'exportar_tabla', {'titulo': 'Fallidas', 'formato': 'xlsx', 'hojas': [
        {'titulo': 'Por motivo', 'herramienta': 'entregas_fallidas', 'campo': 'por_motivo'},
        {'titulo': 'Por zona', 'herramienta': 'demanda_por_zona', 'campo': 'por_zona'}]}, adjuntos)
    assert ok, datos
    assert datos['hojas'] == 2 and adjuntos[0]['formato'] == 'xlsx'
    ruta, _info = ctx.reportes.obtener(2, adjuntos[0]['id'])
    libro = openpyxl.load_workbook(io.BytesIO(ruta.read_bytes()))
    assert libro.sheetnames[:2] == ['Por motivo', 'Por zona']
    valores = [c.value for fila in libro['Por motivo'].iter_rows() for c in fila]
    assert 'Cliente ausente' in valores


async def test_exportar_csv_con_punto_y_coma_y_bom(ctx):
    adjuntos = []
    ok, datos = await _ejecutar(ctx, 'exportar_tabla', {'titulo': 'Motivos', 'formato': 'csv', 'hojas': [
        {'titulo': 'M', 'herramienta': 'entregas_fallidas', 'campo': 'por_motivo'}]}, adjuntos)
    assert ok, datos
    ruta, _info = ctx.reportes.obtener(2, adjuntos[0]['id'])
    texto = ruta.read_bytes()
    assert texto.startswith(b'\xef\xbb\xbf') and b';' in texto and 'Cliente ausente'.encode() in texto


async def test_csv_de_varias_hojas_se_rechaza(ctx):
    hoja = {'titulo': 'M', 'herramienta': 'entregas_fallidas', 'campo': 'por_motivo'}
    ok, datos = await _ejecutar(ctx, 'exportar_tabla', {'titulo': 'X', 'formato': 'csv', 'hojas': [hoja, hoja]})
    assert not ok and 'xlsx' in json.dumps(datos, ensure_ascii=False)


# ------------------------------------------------------------------ gasto y auditoría
def test_tokens_facturables_descuentan_cache():
    assert registro_mod.tokens_facturables({'entrada': 1000, 'cache_lectura': 800, 'salida': 50}) == 200 + 80 + 50


def test_registro_en_memoria_suma_por_usuario_y_dia():
    r = registro_mod.Registro(ZONA)
    r.anotar_uso(USUARIO, 'c1', {'entrada': 100, 'salida': 10, 'cache_lectura': 0})
    r.anotar_uso(USUARIO, 'c1', {'entrada': 50, 'salida': 0, 'cache_lectura': 0})
    r.anotar_uso({'uid': 9, 'login': 'otro'}, 'c2', {'entrada': 999, 'salida': 0})
    assert r.uso_hoy(2) == 160
    r.auditar(USUARIO, 'pregunta', texto='hola')
    r.auditar(USUARIO, 'login')
    assert [e['evento'] for e in r.actividad()] == ['login', 'pregunta']
    assert r.actividad(evento='pregunta')[0]['detalle']['texto'] == 'hola'
    uso = {u['login']: u for u in r.uso_por_usuario()}
    assert uso['admin@x']['tokens'] == 160 and uso['admin@x']['turnos'] == 2


@pytest.fixture
def cliente(monkeypatch):
    monkeypatch.setattr(main, 'odoo', OdooFalso())
    monkeypatch.setattr(main, 'almacen', Almacen())
    monkeypatch.setattr(main, 'registro', registro_mod.Registro(ZONA))
    monkeypatch.setattr(main, 'limite_login', main.Limitador(100, 60))
    monkeypatch.setattr(main, 'limite_chat', main.Limitador(100, 60))
    monkeypatch.setenv('OPENAI_API_KEY', 'prueba')
    c = TestClient(main.app)
    assert c.post('/api/login', json={'login': 'admin@x', 'clave': 'buena'}, headers=CSRF).status_code == 200
    return c


def test_chat_audita_y_cuenta_tokens(cliente, monkeypatch):
    monkeypatch.setattr(main, 'cliente_ia', lambda: IAFalsa([mensaje([bloque_texto('Hola.')])]))
    assert cliente.post('/api/chat', json={'mensaje': 'hola'}, headers=CSRF).status_code == 200
    assert cliente.get('/api/uso').json()['tokens_hoy'] == 15
    eventos = [e['evento'] for e in cliente.get('/api/actividad').json()['eventos']]
    assert eventos[:3] == ['respuesta', 'pregunta', 'login']


def test_tope_diario_bloquea_con_429(cliente, monkeypatch):
    monkeypatch.setattr(main, 'TOPE_TOKENS_DIA', 10)
    main.registro.anotar_uso(USUARIO, 'c', {'entrada': 20, 'salida': 0})
    r = cliente.post('/api/chat', json={'mensaje': 'hola'}, headers=CSRF)
    assert r.status_code == 429 and 'tope diario' in r.json()['detalle']


def test_login_fallido_queda_auditado(cliente):
    cliente.post('/api/login', json={'login': 'admin@x', 'clave': 'mala'}, headers=CSRF)
    assert main.registro.actividad(evento='login_fallido')[0]['login'] == 'admin@x'


# ------------------------------------------------------------------ regenerar
def test_regenerar_reemplaza_la_ultima_respuesta(cliente, monkeypatch):
    ia = IAFalsa([mensaje([bloque_texto('Primera.')]), mensaje([bloque_texto('Segunda.')])])
    monkeypatch.setattr(main, 'cliente_ia', lambda: ia)
    cliente.post('/api/chat', json={'mensaje': '¿ventas?'}, headers=CSRF)
    cid = cliente.get('/api/conversaciones').json()[0]['id']
    r = cliente.post('/api/chat', json={'mensaje': 'x', 'conversacion_id': cid, 'regenerar': True}, headers=CSRF)
    assert r.status_code == 200
    vista = cliente.get(f'/api/conversaciones/{cid}').json()['mensajes']
    assert [m['rol'] for m in vista] == ['usuario', 'asistente']
    assert vista[0]['bloques'][0]['texto'] == '¿ventas?'
    assert 'Segunda.' in json.dumps(vista[1], ensure_ascii=False)
    # El modelo recibió la pregunta original una sola vez (no se duplicó en el historial).
    entradas = [x for x in ia.peticiones[1]['input'] if x.get('role') == 'user']
    assert len(entradas) == 1


def test_regenerar_sin_conversacion_es_400(cliente):
    r = cliente.post('/api/chat', json={'mensaje': 'x', 'regenerar': True}, headers=CSRF)
    assert r.status_code == 400


# ------------------------------------------------------------------ cuenta de servicio tras restaurar Odoo
class _ProxyFalso:
    def __init__(self, servidor):
        self.servidor = servidor

    def execute_kw(self, db, uid, clave, modelo, metodo, args, kwargs):
        self.servidor.llamadas.append((uid, clave))
        if uid not in self.servidor.usuarios.values():
            import xmlrpc.client
            raise xmlrpc.client.Fault(2, f'Record does not exist or has been deleted. (Record: res.users({uid}))')
        return [{'id': 1}]


class _OdooServidorFalso:
    def __init__(self, usuarios):
        self.usuarios = dict(usuarios)  # login -> uid
        self.llamadas = []


def _cliente(servidor):
    from app.odoo import ClienteOdoo
    c = ClienteOdoo('http://odoo', 'db', 'asistente.lectura', 'clave-l', respaldo=('admin', 'clave-a'))
    c._autenticar = lambda login, clave: servidor.usuarios.get(login)
    c._proxy = lambda ruta: _ProxyFalso(servidor)
    return c


def test_sin_cuenta_de_lectura_usa_la_de_respaldo():
    servidor = _OdooServidorFalso({'admin': 2})
    c = _cliente(servidor)
    assert c._ejecutar('res.partner', 'search_read', [[]]) == [{'id': 1}]
    assert c.usando_respaldo and servidor.llamadas[-1] == (2, 'clave-a')


def test_si_el_uid_guardado_desaparece_se_reautentica():
    servidor = _OdooServidorFalso({'asistente.lectura': 13, 'admin': 2})
    c = _cliente(servidor)
    c._ejecutar('res.partner', 'search_read', [[]])
    assert servidor.llamadas[-1] == (13, 'clave-l')
    del servidor.usuarios['asistente.lectura']       # se restauró un respaldo anterior a la cuenta
    assert c._ejecutar('res.partner', 'search_read', [[]]) == [{'id': 1}]
    assert servidor.llamadas[-1] == (2, 'clave-a') and c.usando_respaldo
    servidor.usuarios['asistente.lectura'] = 21      # odoo-init la recrea
    c.olvidar_sesion()
    c._ejecutar('res.partner', 'search_read', [[]])
    assert servidor.llamadas[-1] == (21, 'clave-l') and not c.usando_respaldo


def test_escrituras_siguen_bloqueadas_con_la_cuenta_de_respaldo():
    from app.odoo import ErrorOdoo
    c = _cliente(_OdooServidorFalso({'admin': 2}))
    with pytest.raises(ErrorOdoo):
        c._ejecutar('res.partner', 'unlink', [[1]])


async def test_ranking_de_clientes_de_menor_a_mayor(odoo):
    ok, contenido, _ = await herramientas.ejecutar(odoo, 'ventas_por_cliente', {'sentido': 'menor', 'top': 3})
    assert ok
    llamada = next(x for x in odoo.llamadas if x[0] == 'read_group' and x[4] == ['partner_id'])
    assert llamada[5] == 'amount_total asc' and llamada[6] == 3
    datos = json.loads(contenido)
    assert 'menor a mayor' in datos['criterio'] and 'no aparecen' in datos['nota']
