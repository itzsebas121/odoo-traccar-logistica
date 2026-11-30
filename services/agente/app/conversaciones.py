"""Conversaciones por usuario.

`Almacen` las guarda en memoria (se pierden al reiniciar). `AlmacenPg` las guarda además en PostgreSQL (base
`logistica_agente`, creada al arrancar) y usa la memoria como caché de las conversaciones abiertas: sobreviven a
reinicios y redespliegues. Pensado para un solo proceso de uvicorn (el candado de cada conversación es local).
"""
import asyncio
import logging
import secrets
import threading
import time
from dataclasses import dataclass, field

_logger = logging.getLogger(__name__)

MAX_POR_USUARIO = 50
TTL_S = 24 * 3600
DIAS_RETENCION = 60


@dataclass
class Conversacion:
    id: str
    uid: int
    titulo: str
    creada: float = field(default_factory=time.time)
    actualizada: float = field(default_factory=time.time)
    historial: list = field(default_factory=list)   # mensajes en formato de la API (append-only)
    vista: list = field(default_factory=list)       # lo que muestra la interfaz al recargar
    candado: asyncio.Lock = field(default_factory=asyncio.Lock)

    def tocar(self):
        self.actualizada = time.time()

    def resumen(self):
        return {'id': self.id, 'titulo': self.titulo, 'actualizada': self.actualizada}


class Almacen:
    # Los métodos corren en hilos (asyncio.to_thread): el diccionario se protege con un candado.
    def __init__(self):
        self._datos = {}
        self._mutex = threading.RLock()

    def _purgar(self):
        corte = time.time() - TTL_S
        with self._mutex:
            for cid in [c.id for c in self._datos.values() if c.actualizada < corte and not c.candado.locked()]:
                del self._datos[cid]

    def crear(self, uid, primer_mensaje):
        with self._mutex:
            return self._crear(uid, primer_mensaje)

    def _crear(self, uid, primer_mensaje):
        self._purgar()
        propias = sorted((c for c in self._datos.values() if c.uid == uid), key=lambda c: c.actualizada)
        for vieja in propias[:max(0, len(propias) - MAX_POR_USUARIO + 1)]:
            if not vieja.candado.locked():
                del self._datos[vieja.id]
        titulo = ' '.join(primer_mensaje.split())[:60] or 'Conversación'
        conversacion = Conversacion(id=secrets.token_urlsafe(12), uid=uid, titulo=titulo)
        self._datos[conversacion.id] = conversacion
        return conversacion

    def obtener(self, uid, cid):
        with self._mutex:
            conversacion = self._datos.get(cid)
        # Una conversación ajena se trata igual que una inexistente.
        return conversacion if conversacion and conversacion.uid == uid else None

    def listar(self, uid):
        self._purgar()
        with self._mutex:
            propias = [c for c in self._datos.values() if c.uid == uid]
        return [c.resumen() for c in sorted(propias, key=lambda c: c.actualizada, reverse=True)]

    def borrar(self, uid, cid):
        with self._mutex:
            conversacion = self.obtener(uid, cid)
            if conversacion and not conversacion.candado.locked():
                del self._datos[cid]
                return True
        return False

    def guardar(self, conversacion):
        """En memoria no hay nada que guardar."""


ESQUEMA = """
CREATE TABLE IF NOT EXISTS conversacion (
    id          text PRIMARY KEY,
    uid         integer NOT NULL,
    titulo      text NOT NULL,
    creada      double precision NOT NULL,
    actualizada double precision NOT NULL,
    historial   jsonb NOT NULL DEFAULT '[]',
    vista       jsonb NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS conversacion_uid_actualizada ON conversacion (uid, actualizada DESC);
"""


class AlmacenPg(Almacen):
    """Conversaciones en PostgreSQL con la memoria como caché de las que están en uso."""

    def __init__(self, params, dias=DIAS_RETENCION):
        super().__init__()
        self.params = params
        self.dias = dias
        with self._conectar() as con:
            con.execute(ESQUEMA)

    def _conectar(self):
        import psycopg
        return psycopg.connect(**self.params, connect_timeout=5, autocommit=True)

    def _purgar_bd(self, con, uid):
        con.execute('DELETE FROM conversacion WHERE actualizada < %s', (time.time() - self.dias * 86400,))
        con.execute("""DELETE FROM conversacion WHERE uid = %s AND id NOT IN (
                           SELECT id FROM conversacion WHERE uid = %s ORDER BY actualizada DESC LIMIT %s)""",
                    (uid, uid, MAX_POR_USUARIO))

    def crear(self, uid, primer_mensaje):
        from psycopg.types.json import Jsonb
        conversacion = super().crear(uid, primer_mensaje)
        with self._conectar() as con:
            con.execute('INSERT INTO conversacion (id, uid, titulo, creada, actualizada, historial, vista) '
                        'VALUES (%s, %s, %s, %s, %s, %s, %s)',
                        (conversacion.id, uid, conversacion.titulo, conversacion.creada, conversacion.actualizada,
                         Jsonb([]), Jsonb([])))
            self._purgar_bd(con, uid)
        return conversacion

    def obtener(self, uid, cid):
        conversacion = super().obtener(uid, cid)
        with self._mutex:
            if conversacion or cid in self._datos:
                return conversacion
        with self._conectar() as con:
            fila = con.execute('SELECT id, uid, titulo, creada, actualizada, historial, vista FROM conversacion '
                               'WHERE id = %s AND uid = %s', (cid, uid)).fetchone()
        if not fila:
            return None
        conversacion = Conversacion(id=fila[0], uid=fila[1], titulo=fila[2], creada=fila[3], actualizada=fila[4],
                                    historial=list(fila[5] or []), vista=list(fila[6] or []))
        with self._mutex:
            # Si otro hilo la cargó mientras tanto, se usa esa (un solo candado por conversación).
            conversacion = self._datos.setdefault(conversacion.id, conversacion)
        return conversacion

    def listar(self, uid):
        self._purgar()
        with self._conectar() as con:
            filas = con.execute('SELECT id, titulo, actualizada FROM conversacion WHERE uid = %s '
                                'ORDER BY actualizada DESC LIMIT %s', (uid, MAX_POR_USUARIO)).fetchall()
        return [{'id': f[0], 'titulo': f[1], 'actualizada': f[2]} for f in filas]

    def borrar(self, uid, cid):
        conversacion = self.obtener(uid, cid)
        if not conversacion or conversacion.candado.locked():
            return False
        with self._mutex:
            self._datos.pop(cid, None)
        with self._conectar() as con:
            con.execute('DELETE FROM conversacion WHERE id = %s AND uid = %s', (cid, uid))
        return True

    def guardar(self, conversacion):
        from psycopg.types.json import Jsonb
        try:
            with self._conectar() as con:
                con.execute('UPDATE conversacion SET titulo = %s, actualizada = %s, historial = %s, vista = %s '
                            'WHERE id = %s AND uid = %s',
                            (conversacion.titulo, conversacion.actualizada, Jsonb(conversacion.historial),
                             Jsonb(conversacion.vista), conversacion.id, conversacion.uid))
        except Exception:  # noqa: BLE001 - la conversación sigue en memoria; se reintenta en el próximo turno
            _logger.exception('conversacion_no_guardada id=%s', conversacion.id)


def crear_almacen(config_bd, nombre_base):
    """AlmacenPg si hay PostgreSQL (crea la base si falta); si no, memoria con un aviso en el log."""
    if not config_bd.disponible:
        _logger.warning('conversaciones_en_memoria: falta PGPASSWORD; se pierden al reiniciar el servicio')
        return Almacen()
    params = dict(host=config_bd.host, port=config_bd.puerto, user=config_bd.usuario, password=config_bd.clave)
    for intento in range(3):
        try:
            import psycopg
            from psycopg import sql
            with psycopg.connect(**params, dbname='postgres', connect_timeout=5, autocommit=True) as con:
                existe = con.execute('SELECT 1 FROM pg_database WHERE datname = %s', (nombre_base,)).fetchone()
                if not existe:
                    con.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(nombre_base)))
                    _logger.info('conversaciones_base_creada base=%s', nombre_base)
            return AlmacenPg(dict(params, dbname=nombre_base))
        except Exception as exc:  # noqa: BLE001
            _logger.warning('conversaciones_sin_postgres intento=%s detalle=%s', intento + 1,
                            str(exc).splitlines()[0][:200] if str(exc) else type(exc).__name__)
            time.sleep(2)
    _logger.warning('conversaciones_en_memoria: no se pudo usar PostgreSQL; se pierden al reiniciar el servicio')
    return Almacen()
