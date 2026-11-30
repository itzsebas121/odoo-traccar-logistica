"""Servicio del asistente del administrador: API (login, conversaciones, chat en streaming) + interfaz React.

La interfaz se sirve desde este mismo servicio: navegador y API comparten origen, así que no hay CORS.
"""
import asyncio
import hmac
import json
import logging
import os
import time
from collections import defaultdict, deque
from pathlib import Path

import openai
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.sessions import SessionMiddleware

from . import agente, basedatos, herramientas, reportes, tablero
from .registro import crear_registro
from .config import cargar
from .conversaciones import crear_almacen
from .odoo import ClienteOdoo, ErrorOdoo

logging.basicConfig(level=logging.INFO)
_logger = logging.getLogger('agente')

config = cargar()
odoo = ClienteOdoo(config.odoo_url, config.odoo_db, config.odoo_user, config.odoo_password,
                   respaldo=config.odoo_respaldo)
_cliente_ia = None
config_bd = basedatos.ConfigBD.desde_entorno()
almacen = crear_almacen(config_bd, os.environ.get('AGENTE_DB_NAME') or 'logistica_agente')
registro = crear_registro(almacen, config.zona_horaria)
# Tope diario de tokens por usuario (la entrada leída del caché cuenta un 10 %). 0 = sin tope.
TOPE_TOKENS_DIA = int(os.environ.get('AGENTE_TOPE_TOKENS_DIA') or 2_000_000)
almacen_reportes = reportes.Almacen(os.environ.get('AGENTE_DIR_REPORTES') or '/reportes',
                                    dias=int(os.environ.get('AGENTE_REPORTES_DIAS') or reportes.DIAS_RETENCION))
dwh = tablero.Dwh.desde_entorno()
if not dwh.params['password']:
    # Sin esto el tablero responde 503 y el motivo solo aparece al abrirlo: se avisa desde el arranque.
    _logger.warning('tablero_sin_configurar: falta DWH_DB_PASSWORD (rol dwh_ro). Definala en el entorno (Dokploy: '
                    'Environment) y redespliegue; etl-scheduler crea el DWH y sus vistas al arrancar.')
cache_tablero = tablero.Cache()
operacion_bd = asyncio.Lock()
MAX_SUBIDA_BYTES = int(os.environ.get('AGENTE_MAX_SUBIDA_MB') or 2048) * 1024 * 1024
CONFIRMACION_RESTAURAR = 'RESTAURAR'

STATIC_DIR = Path(os.environ.get('AGENTE_STATIC_DIR') or Path(__file__).resolve().parent.parent / 'static')
CABECERA_CSRF = 'x-agente'


def cliente_ia():
    """Cliente de OpenAI creado al primer uso: sin OPENAI_API_KEY el servicio arranca igual y lo avisa en el chat."""
    global _cliente_ia
    if _cliente_ia is None:
        _cliente_ia = openai.AsyncOpenAI(timeout=600, max_retries=2)
    return _cliente_ia


def crear_contexto(usuario):
    return herramientas.Contexto(odoo=odoo, dwh=dwh, cache=cache_tablero, zona=config.zona_horaria,
                                 usuario=usuario, reportes=almacen_reportes)


class Limitador:
    """Ventana deslizante en memoria por clave (IP o usuario)."""

    def __init__(self, limite, ventana_s):
        self.limite, self.ventana = limite, ventana_s
        self._marcas = defaultdict(deque)

    def permitir(self, clave):
        ahora = time.monotonic()
        marcas = self._marcas[clave]
        while marcas and marcas[0] <= ahora - self.ventana:
            marcas.popleft()
        if len(marcas) >= self.limite:
            return False
        marcas.append(ahora)
        return True


limite_login = Limitador(10, 300)
limite_chat = Limitador(30, 600)
limite_maestra = Limitador(10, 900)

app = FastAPI(title='Asistente del administrador', docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(SessionMiddleware, secret_key=config.session_secret, session_cookie='agente_sesion',
                   max_age=config.sesion_horas * 3600, same_site='lax', https_only=config.cookie_segura)


@app.middleware('http')
async def cabeceras_seguridad(request: Request, call_next):
    respuesta = await call_next(request)
    respuesta.headers.setdefault('X-Content-Type-Options', 'nosniff')
    respuesta.headers.setdefault('Referrer-Policy', 'same-origin')
    respuesta.headers.setdefault('X-Frame-Options', 'DENY')
    respuesta.headers.setdefault(
        'Content-Security-Policy',
        "default-src 'self'; img-src 'self' data: https://server.arcgisonline.com; style-src 'self' 'unsafe-inline'; font-src 'self' data:; "
        "connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'")
    if request.url.path.startswith('/api/'):
        respuesta.headers.setdefault('Cache-Control', 'no-store')
    return respuesta


# ------------------------------------------------------------------ seguridad
def exigir_csrf(request: Request):
    # Una cabecera propia no se puede enviar desde otro sitio sin CORS (y este servicio no habilita CORS).
    if request.headers.get(CABECERA_CSRF) != '1':
        raise HTTPException(403, 'Solicitud no permitida.')


def usuario_actual(request: Request):
    usuario = request.session.get('usuario')
    if not usuario:
        raise HTTPException(401, 'Inicie sesión.')
    return usuario


def _ip(request: Request):
    return request.client.host if request.client else 'desconocida'


# ------------------------------------------------------------------ API
class EntradaLogin(BaseModel):
    login: str = Field(min_length=1, max_length=200)
    clave: str = Field(min_length=1, max_length=500)


class EntradaChat(BaseModel):
    mensaje: str = Field(min_length=1, max_length=4000)
    conversacion_id: str | None = Field(None, max_length=40)
    # Regenerar: descarta la última respuesta y vuelve a responder el último mensaje del usuario.
    regenerar: bool = False


@app.get('/api/salud')
async def salud():
    return {'estado': 'ok', 'modelo': config.modelo, 'ia_configurada': bool(os.environ.get('OPENAI_API_KEY'))}


@app.post('/api/login', dependencies=[Depends(exigir_csrf)])
async def login(datos: EntradaLogin, request: Request):
    if not limite_login.permitir(_ip(request)):
        raise HTTPException(429, 'Demasiados intentos. Espere unos minutos.')
    try:
        uid = await odoo.autenticar_persona(datos.login.strip(), datos.clave)
        usuario = await odoo.datos_admin(uid, config.grupo_admin, clave=datos.clave) if uid else None
    except ErrorOdoo as exc:
        _logger.warning('login_odoo_error %s', exc)
        raise HTTPException(503, 'No se pudo contactar con Odoo. Intente de nuevo.') from None
    if not uid:
        await asyncio.to_thread(registro.auditar, {'login': datos.login.strip()[:200]}, 'login_fallido', ip=_ip(request))
        raise HTTPException(401, 'Usuario o contraseña incorrectos.')
    if not usuario:
        await asyncio.to_thread(registro.auditar, {'uid': uid, 'login': datos.login.strip()[:200]}, 'login_denegado',
                                ip=_ip(request))
        raise HTTPException(403, 'El asistente es solo para administradores de Odoo.')
    request.session.clear()
    request.session['usuario'] = {'uid': uid, 'nombre': usuario['name'], 'login': usuario['login']}
    await asyncio.to_thread(registro.auditar, request.session['usuario'], 'login', ip=_ip(request))
    return {'nombre': usuario['name'], 'login': usuario['login']}


@app.post('/api/logout', dependencies=[Depends(exigir_csrf)])
async def logout(request: Request):
    request.session.clear()
    return {'ok': True}


@app.get('/api/yo')
async def yo(usuario=Depends(usuario_actual)):
    return {'nombre': usuario['nombre'], 'login': usuario['login'], 'modelo': config.modelo}


@app.get('/api/conversaciones')
async def listar(usuario=Depends(usuario_actual)):
    return await asyncio.to_thread(almacen.listar, usuario['uid'])


@app.get('/api/conversaciones/{cid}')
async def detalle(cid: str, usuario=Depends(usuario_actual)):
    conversacion = await asyncio.to_thread(almacen.obtener, usuario['uid'], cid)
    if not conversacion:
        raise HTTPException(404, 'Conversación no encontrada.')
    return {**conversacion.resumen(), 'mensajes': conversacion.vista}


@app.delete('/api/conversaciones/{cid}', dependencies=[Depends(exigir_csrf)])
async def borrar(cid: str, usuario=Depends(usuario_actual)):
    if not await asyncio.to_thread(almacen.borrar, usuario['uid'], cid):
        raise HTTPException(404, 'Conversación no encontrada o en uso.')
    return {'ok': True}


def _sse(evento, datos):
    return f'event: {evento}\ndata: {json.dumps(datos, ensure_ascii=False, default=str)}\n\n'


@app.post('/api/chat', dependencies=[Depends(exigir_csrf)])
async def chat(datos: EntradaChat, usuario=Depends(usuario_actual)):
    uid = usuario['uid']
    if not limite_chat.permitir(uid):
        raise HTTPException(429, 'Demasiados mensajes seguidos. Espere unos minutos.')
    if TOPE_TOKENS_DIA and await asyncio.to_thread(registro.uso_hoy, uid) >= TOPE_TOKENS_DIA:
        raise HTTPException(429, 'Se alcanzó el tope diario de uso del asistente. Vuelva a intentarlo mañana o pida '
                                 'a quien administra el sistema que lo amplíe (AGENTE_TOPE_TOKENS_DIA).')
    if datos.regenerar and not datos.conversacion_id:
        raise HTTPException(400, 'Para regenerar indique la conversación.')
    if datos.conversacion_id:
        conversacion = await asyncio.to_thread(almacen.obtener, uid, datos.conversacion_id)
        if not conversacion:
            raise HTTPException(404, 'Conversación no encontrada.')
    else:
        conversacion = await asyncio.to_thread(almacen.crear, uid, datos.mensaje)
    if conversacion.candado.locked():
        raise HTTPException(409, 'Esta conversación ya está respondiendo.')

    async def flujo():
        async with conversacion.candado:
            mensaje = datos.mensaje
            if datos.regenerar:
                mensaje = _quitar_ultimo_turno(conversacion) or mensaje
            conversacion.vista.append({'rol': 'usuario', 'bloques': [{'tipo': 'texto', 'texto': mensaje}]})
            yield _sse('conversacion', conversacion.resumen())
            if not os.environ.get('OPENAI_API_KEY'):
                mensaje = 'Falta configurar OPENAI_API_KEY en el servicio del asistente.'
                conversacion.vista.append({'rol': 'asistente', 'bloques': [{'tipo': 'error', 'texto': mensaje}]})
                yield _sse('error', {'mensaje': mensaje})
                return
            ctx = crear_contexto(usuario)
            usadas, resultado = [], 'cortada'
            await asyncio.to_thread(registro.auditar, usuario, 'pregunta', conversacion=conversacion.id,
                                    texto=mensaje, regenerada=datos.regenerar)
            try:
                async for evento in agente.ejecutar_turno(cliente_ia(), ctx, config, conversacion, mensaje):
                    tipo, contenido = evento['evento'], evento['datos']
                    if tipo == 'herramienta':
                        usadas.append(contenido['nombre'])
                    elif tipo == 'archivo':
                        await asyncio.to_thread(registro.auditar, usuario, 'archivo_generado',
                                                conversacion=conversacion.id, id=contenido['id'],
                                                formato=contenido.get('formato'), titulo=contenido.get('titulo'))
                    elif tipo == 'fin':
                        resultado = 'ok'
                        await asyncio.to_thread(registro.anotar_uso, usuario, conversacion.id, contenido['uso'])
                    elif tipo == 'error':
                        resultado = 'error'
                    yield _sse(tipo, contenido)
            finally:
                await asyncio.to_thread(almacen.guardar, conversacion)
                await asyncio.to_thread(registro.auditar, usuario, 'respuesta', conversacion=conversacion.id,
                                        resultado=resultado, herramientas=usadas)

    return StreamingResponse(flujo(), media_type='text/event-stream',
                             headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


def _quitar_ultimo_turno(conversacion):
    """Quita el último mensaje del usuario y la respuesta que le siguió (vista e historial); devuelve su texto."""
    texto = None
    for i in range(len(conversacion.vista) - 1, -1, -1):
        if conversacion.vista[i].get('rol') == 'usuario':
            texto = ''.join(b.get('texto', '') for b in conversacion.vista[i]['bloques'])
            del conversacion.vista[i:]
            break
    for i in range(len(conversacion.historial) - 1, -1, -1):
        if conversacion.historial[i].get('role') == 'user':
            del conversacion.historial[i:]
            break
    return texto


@app.get('/api/uso')
async def uso(usuario=Depends(usuario_actual)):
    hoy = await asyncio.to_thread(registro.uso_hoy, usuario['uid'])
    return {'tokens_hoy': hoy, 'tope_dia': TOPE_TOKENS_DIA or None}


@app.get('/api/actividad')
async def actividad(evento: str | None = None, limite: int = 200, _usuario=Depends(usuario_actual)):
    """Auditoría (quién entró, qué preguntó, qué generó o descargó) y uso de tokens por usuario y día."""
    limite = max(1, min(limite, 1000))
    eventos = await asyncio.to_thread(registro.actividad, limite, evento)
    uso_dias = await asyncio.to_thread(registro.uso_por_usuario, 30)
    return {'eventos': eventos, 'uso': uso_dias, 'tope_dia': TOPE_TOKENS_DIA or None}


@app.get('/api/reportes/{rid}')
async def descargar_reporte(rid: str, usuario=Depends(usuario_actual)):
    """PDF generado por el asistente. Un reporte de otro usuario se trata como inexistente."""
    encontrado = await asyncio.to_thread(almacen_reportes.obtener, usuario['uid'], rid)
    if not encontrado:
        raise HTTPException(404, 'Reporte no encontrado o vencido. Pida al asistente que lo genere de nuevo.')
    ruta, info = encontrado
    await asyncio.to_thread(registro.auditar, usuario, 'descarga', id=rid, nombre=info['nombre'])
    return FileResponse(ruta, filename=info['nombre'], media_type=reportes.FORMATOS[info.get('formato', 'pdf')])


# ------------------------------------------------------------------ base de datos (respaldos y restauración)
def _exigir_bd_disponible():
    if not config_bd.disponible:
        raise HTTPException(503, 'La gestión de la base no está configurada en este servicio (falta PGPASSWORD).')


def _exigir_clave_maestra(usuario, clave):
    """Cada operación sobre la base pide la contraseña maestra de Odoo (además de la sesión de administrador)."""
    esperada = os.environ.get('ODOO_MASTER_PASSWORD') or ''
    if not esperada:
        raise HTTPException(503, 'Falta ODOO_MASTER_PASSWORD en el servicio del asistente.')
    if not limite_maestra.permitir(usuario['uid']):
        raise HTTPException(429, 'Demasiados intentos con la contraseña maestra. Espere unos minutos.')
    if not hmac.compare_digest((clave or '').encode(), esperada.encode()):
        _logger.warning('bd_clave_maestra_incorrecta usuario=%s', usuario['login'])
        raise HTTPException(403, 'Contraseña maestra incorrecta.')


async def _en_exclusiva(funcion, *args):
    if operacion_bd.locked():
        raise HTTPException(409, 'Ya hay una operación de base de datos en curso. Espere a que termine.')
    async with operacion_bd:
        try:
            return await asyncio.to_thread(funcion, *args)
        except basedatos.ErrorBD as exc:
            raise HTTPException(400, str(exc)) from None


class EntradaRespaldo(BaseModel):
    base: str = Field(pattern='^(odoo|traccar)$')
    clave_maestra: str = Field(min_length=1, max_length=500)


class EntradaClave(BaseModel):
    clave_maestra: str = Field(min_length=1, max_length=500)


@app.get('/api/bd')
async def bd_estado(_usuario=Depends(usuario_actual)):
    _exigir_bd_disponible()
    datos = await asyncio.to_thread(basedatos.estado, config_bd)
    return {**datos, 'en_curso': operacion_bd.locked(), 'max_subida_mb': MAX_SUBIDA_BYTES // (1024 * 1024)}


@app.post('/api/bd/respaldos', dependencies=[Depends(exigir_csrf)])
async def bd_respaldar(datos: EntradaRespaldo, usuario=Depends(usuario_actual)):
    _exigir_bd_disponible()
    _exigir_clave_maestra(usuario, datos.clave_maestra)
    await asyncio.to_thread(registro.auditar, usuario, 'bd_respaldo', base=datos.base)
    ruta = await _en_exclusiva(basedatos.respaldar, config_bd, datos.base)
    return {'nombre': ruta.name, 'tamano_bytes': ruta.stat().st_size}


@app.get('/api/bd/respaldos/{nombre}')
async def bd_descargar(nombre: str, usuario=Depends(usuario_actual)):
    _exigir_bd_disponible()
    try:
        ruta = basedatos.ruta_respaldo(config_bd, nombre)
    except basedatos.ErrorBD as exc:
        raise HTTPException(404, str(exc)) from None
    _logger.info('bd_descarga archivo=%s usuario=%s', nombre, usuario['login'])
    return FileResponse(ruta, filename=ruta.name, media_type='application/octet-stream')


@app.post('/api/bd/respaldos/{nombre}/borrar', dependencies=[Depends(exigir_csrf)])
async def bd_borrar(nombre: str, datos: EntradaClave, usuario=Depends(usuario_actual)):
    _exigir_bd_disponible()
    _exigir_clave_maestra(usuario, datos.clave_maestra)
    try:
        basedatos.borrar(config_bd, nombre)
    except basedatos.ErrorBD as exc:
        raise HTTPException(404, str(exc)) from None
    await asyncio.to_thread(registro.auditar, usuario, 'bd_borrado', archivo=nombre)
    return {'ok': True}


@app.post('/api/bd/restaurar', dependencies=[Depends(exigir_csrf)])
async def bd_restaurar(
    usuario=Depends(usuario_actual),
    base: str = Form(pattern='^(odoo|traccar)$'),
    clave_maestra: str = Form(min_length=1, max_length=500),
    confirmacion: str = Form(max_length=40),
    nombre: str | None = Form(None, max_length=200),
    archivo: UploadFile | None = File(None),
):
    """Restaura desde un respaldo guardado (`nombre`) o desde un archivo subido (`archivo`)."""
    _exigir_bd_disponible()
    _exigir_clave_maestra(usuario, clave_maestra)
    if confirmacion.strip().upper() != CONFIRMACION_RESTAURAR:
        raise HTTPException(400, f'Escriba {CONFIRMACION_RESTAURAR} para confirmar.')
    if operacion_bd.locked():
        raise HTTPException(409, 'Ya hay una operación de base de datos en curso. Espere a que termine.')
    if archivo is not None and archivo.filename:
        try:
            destino = config_bd.dir_respaldos / basedatos.nombre_para_subida(base, archivo.filename)
        except basedatos.ErrorBD as exc:
            raise HTTPException(400, str(exc)) from None
        config_bd.dir_respaldos.mkdir(parents=True, exist_ok=True)
        await _guardar_subida(archivo, destino)
        ruta = destino
    elif nombre:
        try:
            ruta = basedatos.ruta_respaldo(config_bd, nombre)
        except basedatos.ErrorBD as exc:
            raise HTTPException(404, str(exc)) from None
        if not ruta.name.startswith(f'{base}_'):
            raise HTTPException(400, f'Ese respaldo no es de {base}.')
    else:
        raise HTTPException(400, 'Elija un respaldo guardado o suba un archivo.')
    await asyncio.to_thread(registro.auditar, usuario, 'bd_restaurar', base=base, archivo=ruta.name)
    try:
        return await _en_exclusiva(basedatos.restaurar, config_bd, base, ruta, usuario['login'])
    finally:
        if base == 'odoo':
            odoo.olvidar_sesion()  # los usuarios e ids son los del respaldo: se vuelve a iniciar sesión


async def _guardar_subida(archivo: UploadFile, destino):
    parcial = destino.with_suffix('.parcial')
    total = 0
    try:
        with open(parcial, 'wb') as salida:
            while bloque := await archivo.read(1024 * 1024):
                total += len(bloque)
                if total > MAX_SUBIDA_BYTES:
                    raise HTTPException(413, f'El archivo supera {MAX_SUBIDA_BYTES // (1024 * 1024)} MB.')
                salida.write(bloque)
        parcial.rename(destino)
    finally:
        parcial.unlink(missing_ok=True)
        await archivo.close()


@app.exception_handler(HTTPException)
async def error_http(_request: Request, exc: HTTPException):
    return JSONResponse({'detalle': exc.detail}, status_code=exc.status_code)


# ------------------------------------------------------------------ tablero (DWH, solo lectura)
async def _seccion(nombre, filtros=None, **extra):
    """filtros: dict con desde, hasta, procedencia, zona, categoria y conductor (los que vengan)."""
    try:
        f = tablero.filtros(**(filtros or {}))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    clave = (nombre, f.clave(), tuple(sorted(extra.items())))
    fn = tablero.SECCIONES[nombre]
    try:
        return await asyncio.to_thread(cache_tablero.obtener, clave, lambda: fn(dwh, f, **extra))
    except tablero.SinDwh as exc:
        # el detalle técnico (qué comando correr) va al log; el usuario del tablero ve un mensaje simple
        _logger.warning('tablero_sin_datos seccion=%s detalle=%s', nombre, exc)
        raise HTTPException(503, tablero.MENSAJE_USUARIO) from exc


@app.get('/api/tablero/resumen')
async def tablero_resumen(desde: str | None = None, hasta: str | None = None, procedencia: str | None = None,
                          zona: str | None = None, categoria: str | None = None, _usuario=Depends(usuario_actual)):
    return await _seccion('resumen', dict(desde=desde, hasta=hasta, procedencia=procedencia, zona=zona,
                                          categoria=categoria))


@app.get('/api/tablero/demanda')
async def tablero_demanda(desde: str | None = None, hasta: str | None = None, procedencia: str | None = None,
                          zona: str | None = None, categoria: str | None = None, _usuario=Depends(usuario_actual)):
    return await _seccion('demanda', dict(desde=desde, hasta=hasta, procedencia=procedencia, zona=zona,
                                          categoria=categoria))


@app.get('/api/tablero/pronostico')
async def tablero_pronostico(desde: str | None = None, hasta: str | None = None, procedencia: str | None = None,
                             zona: str | None = None, categoria: str | None = None, _usuario=Depends(usuario_actual)):
    return await _seccion('pronostico', dict(desde=desde, hasta=hasta, procedencia=procedencia, zona=zona,
                                             categoria=categoria))


@app.get('/api/tablero/pronostico_detalle')
async def tablero_pronostico_detalle(producto_sk: int | None = None, desde: str | None = None,
                                     hasta: str | None = None, procedencia: str | None = None,
                                     zona: str | None = None, categoria: str | None = None,
                                     _usuario=Depends(usuario_actual)):
    return await _seccion('pronostico_detalle', dict(desde=desde, hasta=hasta, procedencia=procedencia, zona=zona,
                                                      categoria=categoria), producto_sk=producto_sk)


@app.get('/api/tablero/operacion')
async def tablero_operacion(desde: str | None = None, hasta: str | None = None, procedencia: str | None = None,
                            zona: str | None = None, conductor: str | None = None,
                            _usuario=Depends(usuario_actual)):
    return await _seccion('operacion', dict(desde=desde, hasta=hasta, procedencia=procedencia, zona=zona,
                                            conductor=conductor))


@app.get('/api/tablero/clientes')
async def tablero_clientes(desde: str | None = None, hasta: str | None = None, procedencia: str | None = None,
                           zona: str | None = None, _usuario=Depends(usuario_actual)):
    return await _seccion('clientes', dict(desde=desde, hasta=hasta, procedencia=procedencia, zona=zona))


@app.get('/api/tablero/opciones')
async def tablero_opciones(_usuario=Depends(usuario_actual)):
    """Valores de los filtros: zonas, categorías y conductores."""
    return await _seccion('opciones')


# ------------------------------------------------------------------ interfaz (SPA)
if STATIC_DIR.is_dir():
    app.mount('/assets', StaticFiles(directory=STATIC_DIR / 'assets'), name='assets')

    @app.get('/{ruta:path}', include_in_schema=False)
    async def spa(ruta: str):
        if ruta.startswith('api/'):
            raise HTTPException(404, 'No encontrado.')
        archivo = (STATIC_DIR / ruta).resolve()
        if ruta and archivo.is_file() and archivo.is_relative_to(STATIC_DIR.resolve()):
            return FileResponse(archivo)
        return FileResponse(STATIC_DIR / 'index.html', headers={'Cache-Control': 'no-cache'})
