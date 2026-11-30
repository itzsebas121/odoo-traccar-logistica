"""Uso (tokens) y auditoría del asistente.

Cada turno anota los tokens que gastó, por usuario y día, para aplicar un tope diario. La auditoría guarda quién entró,
qué preguntó, qué herramientas se usaron y qué archivos se generaron o descargaron. Con PostgreSQL vive en la base
del asistente (la misma de las conversaciones); sin ella, en memoria (se pierde al reiniciar).
"""
import logging
import threading
import time
from collections import deque
from datetime import datetime
from zoneinfo import ZoneInfo

_logger = logging.getLogger(__name__)

MAX_DETALLE = 2000
DIAS_AUDITORIA = 180
MAX_MEMORIA = 5000

ESQUEMA = """
CREATE TABLE IF NOT EXISTS uso_tokens (
    id            bigserial PRIMARY KEY,
    momento       double precision NOT NULL,
    dia           date NOT NULL,
    uid           integer NOT NULL,
    login         text NOT NULL,
    conversacion  text,
    entrada       integer NOT NULL DEFAULT 0,
    salida        integer NOT NULL DEFAULT 0,
    cache_lectura integer NOT NULL DEFAULT 0,
    razonamiento  integer NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS uso_tokens_uid_dia ON uso_tokens (uid, dia);
CREATE TABLE IF NOT EXISTS auditoria (
    id       bigserial PRIMARY KEY,
    momento  double precision NOT NULL,
    uid      integer,
    login    text,
    evento   text NOT NULL,
    detalle  jsonb NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS auditoria_momento ON auditoria (momento DESC);
"""


def tokens_facturables(uso):
    """Tokens que cuentan para el tope: la entrada leída del caché vale una décima parte."""
    entrada = int(uso.get('entrada') or 0)
    cache = int(uso.get('cache_lectura') or 0)
    return max(0, entrada - cache) + cache // 10 + int(uso.get('salida') or 0)


def _recortar(detalle):
    limpio = {}
    for k, v in (detalle or {}).items():
        if isinstance(v, str) and len(v) > MAX_DETALLE:
            v = v[:MAX_DETALLE] + '…'
        limpio[k] = v
    return limpio


class Registro:
    """En memoria (sin PostgreSQL)."""

    def __init__(self, zona='America/Guayaquil'):
        self.zona = zona
        self._uso = deque(maxlen=MAX_MEMORIA)
        self._auditoria = deque(maxlen=MAX_MEMORIA)
        self._mutex = threading.Lock()

    def _hoy(self):
        return datetime.now(ZoneInfo(self.zona)).date()

    def anotar_uso(self, usuario, conversacion, uso):
        with self._mutex:
            self._uso.append({'momento': time.time(), 'dia': self._hoy(), 'uid': usuario['uid'],
                              'login': usuario.get('login', ''), 'conversacion': conversacion, **uso})

    def uso_hoy(self, uid):
        hoy = self._hoy()
        with self._mutex:
            return sum(tokens_facturables(u) for u in self._uso if u['uid'] == uid and u['dia'] == hoy)

    def auditar(self, usuario, evento, **detalle):
        usuario = usuario or {}
        fila = {'momento': time.time(), 'uid': usuario.get('uid'), 'login': usuario.get('login'), 'evento': evento,
                'detalle': _recortar(detalle)}
        _logger.info('auditoria evento=%s login=%s', evento, fila['login'])
        with self._mutex:
            self._auditoria.append(fila)

    def actividad(self, limite=200, evento=None):
        with self._mutex:
            filas = [f for f in self._auditoria if not evento or f['evento'] == evento]
        return list(reversed(filas))[:limite]

    def uso_por_usuario(self, dias=30):
        corte = time.time() - dias * 86400
        resumen = {}
        with self._mutex:
            for u in self._uso:
                if u['momento'] < corte:
                    continue
                r = resumen.setdefault((u['login'], u['dia'].isoformat()), {'login': u['login'],
                                                                              'dia': u['dia'].isoformat(),
                                                                              'turnos': 0, 'tokens': 0})
                r['turnos'] += 1
                r['tokens'] += tokens_facturables(u)
        return sorted(resumen.values(), key=lambda r: (r['dia'], r['tokens']), reverse=True)


class RegistroPg(Registro):
    def __init__(self, params, zona='America/Guayaquil'):
        super().__init__(zona)
        self.params = params
        with self._conectar() as con:
            con.execute(ESQUEMA)
            con.execute('DELETE FROM auditoria WHERE momento < %s', (time.time() - DIAS_AUDITORIA * 86400,))

    def _conectar(self):
        import psycopg
        return psycopg.connect(**self.params, connect_timeout=5, autocommit=True)

    def anotar_uso(self, usuario, conversacion, uso):
        try:
            with self._conectar() as con:
                con.execute('INSERT INTO uso_tokens (momento, dia, uid, login, conversacion, entrada, salida, '
                            'cache_lectura, razonamiento) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)',
                            (time.time(), self._hoy(), usuario['uid'], usuario.get('login', ''), conversacion,
                             int(uso.get('entrada') or 0), int(uso.get('salida') or 0),
                             int(uso.get('cache_lectura') or 0), int(uso.get('razonamiento') or 0)))
        except Exception:  # noqa: BLE001
            _logger.exception('uso_no_anotado uid=%s', usuario.get('uid'))

    def uso_hoy(self, uid):
        with self._conectar() as con:
            fila = con.execute('SELECT COALESCE(SUM(GREATEST(entrada - cache_lectura, 0) + cache_lectura / 10 '
                               '+ salida), 0) FROM uso_tokens WHERE uid = %s AND dia = %s',
                               (uid, self._hoy())).fetchone()
        return int(fila[0] or 0)

    def auditar(self, usuario, evento, **detalle):
        from psycopg.types.json import Jsonb
        usuario = usuario or {}
        _logger.info('auditoria evento=%s login=%s', evento, usuario.get('login'))
        try:
            with self._conectar() as con:
                con.execute('INSERT INTO auditoria (momento, uid, login, evento, detalle) VALUES (%s, %s, %s, %s, %s)',
                            (time.time(), usuario.get('uid'), usuario.get('login'), evento,
                             Jsonb(_recortar(detalle))))
        except Exception:  # noqa: BLE001
            _logger.exception('auditoria_no_guardada evento=%s', evento)

    def actividad(self, limite=200, evento=None):
        with self._conectar() as con:
            filas = con.execute('SELECT momento, uid, login, evento, detalle FROM auditoria '
                                'WHERE %(e)s::text IS NULL OR evento = %(e)s ORDER BY momento DESC LIMIT %(n)s',
                                {'e': evento, 'n': limite}).fetchall()
        return [{'momento': f[0], 'uid': f[1], 'login': f[2], 'evento': f[3], 'detalle': f[4]} for f in filas]

    def uso_por_usuario(self, dias=30):
        with self._conectar() as con:
            filas = con.execute("""
                SELECT login, dia, COUNT(*), SUM(GREATEST(entrada - cache_lectura, 0) + cache_lectura / 10 + salida)
                FROM uso_tokens WHERE momento >= %s GROUP BY login, dia ORDER BY dia DESC, 4 DESC""",
                                (time.time() - dias * 86400,)).fetchall()
        return [{'login': f[0], 'dia': f[1].isoformat(), 'turnos': int(f[2]), 'tokens': int(f[3] or 0)}
                for f in filas]


def crear_registro(almacen, zona):
    """Usa la misma base que las conversaciones si están en PostgreSQL."""
    params = getattr(almacen, 'params', None)
    if params:
        try:
            return RegistroPg(params, zona)
        except Exception as exc:  # noqa: BLE001
            _logger.warning('registro_en_memoria detalle=%s', str(exc).splitlines()[0][:200] if str(exc) else exc)
    return Registro(zona)
