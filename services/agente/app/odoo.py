"""Cliente XML-RPC minimo de Odoo. Solo expone lecturas; las herramientas no pueden escribir."""
import asyncio
import logging
import xmlrpc.client

_logger = logging.getLogger(__name__)

TIMEOUT_S = 20


class ErrorOdoo(RuntimeError):
    """Odoo no respondio o rechazo la consulta (mensaje sin credenciales)."""


class _Transporte(xmlrpc.client.Transport):
    def __init__(self, timeout):
        super().__init__()
        self._timeout = timeout

    def make_connection(self, host):
        conexion = super().make_connection(host)
        conexion.timeout = self._timeout
        return conexion


class _TransporteSeguro(xmlrpc.client.SafeTransport):
    def __init__(self, timeout):
        super().__init__()
        self._timeout = timeout

    def make_connection(self, host):
        conexion = super().make_connection(host)
        conexion.timeout = self._timeout
        return conexion


class ClienteOdoo:
    # Unicas operaciones permitidas sobre los modelos (lectura).
    METODOS_LECTURA = frozenset({'search_read', 'read_group', 'search_count', 'read'})

    def __init__(self, url, db, usuario, clave, respaldo=None):
        """`respaldo` = (usuario, clave) de reserva (ODOO_USER) por si la cuenta de solo lectura no existe, p. ej.
        tras restaurar un respaldo de Odoo anterior a ella. Igual solo se hacen lecturas."""
        self.url = url
        self.db = db
        self.usuario = usuario
        self.clave = clave
        self.respaldo = respaldo if respaldo and respaldo[1] and respaldo[0] != usuario else None
        self._uid = None
        self._clave_activa = clave
        self.usando_respaldo = False

    # ServerProxy no es seguro entre hilos: uno nuevo por llamada.
    def _proxy(self, ruta):
        transporte = (_TransporteSeguro if self.url.startswith('https') else _Transporte)(TIMEOUT_S)
        return xmlrpc.client.ServerProxy(f'{self.url}/xmlrpc/2/{ruta}', allow_none=True, transport=transporte)

    def _autenticar(self, login, clave):
        try:
            return self._proxy('common').authenticate(self.db, login, clave, {}) or None
        except (OSError, xmlrpc.client.Error) as exc:
            raise ErrorOdoo(f'Odoo no responde ({type(exc).__name__}).') from None

    def _uid_servicio(self):
        if not self._uid:
            if not self.clave:
                raise ErrorOdoo('Falta ODOO_PASSWORD / ODOO_ADMIN_PASSWORD para consultar Odoo.')
            uid, clave, respaldo = self._autenticar(self.usuario, self.clave), self.clave, False
            if not uid and self.respaldo:
                uid, clave, respaldo = self._autenticar(*self.respaldo), self.respaldo[1], True
                if uid:
                    _logger.warning('odoo_cuenta_lectura_no_disponible: «%s» no inicia sesion (¿se restauro un '
                                    'respaldo anterior a ella?). Se usa %s hasta recrearla con odoo-init.',
                                    self.usuario, self.respaldo[0])
            if not uid:
                raise ErrorOdoo('La cuenta de servicio de Odoo no pudo iniciar sesion.')
            self._uid, self._clave_activa, self.usando_respaldo = uid, clave, respaldo
        return self._uid

    def olvidar_sesion(self):
        """Vuelve a autenticar en la próxima llamada (tras restaurar la base o si el usuario dejó de existir)."""
        self._uid = None

    def _ejecutar(self, modelo, metodo, args, kwargs=None, reintento=True):
        if metodo not in self.METODOS_LECTURA:
            raise ErrorOdoo(f'Operacion no permitida: {metodo}')
        try:
            uid = self._uid_servicio()
            return self._proxy('object').execute_kw(
                self.db, uid, self._clave_activa, modelo, metodo, args, kwargs or {})
        except xmlrpc.client.Fault as exc:
            texto = str(exc.faultString)
            # La base cambió debajo (restauración): el uid guardado ya no existe o su clave no vale. Se reautentica.
            if reintento and ('does not exist' in texto or 'AccessDenied' in texto or 'Access Denied' in texto):
                self.olvidar_sesion()
                return self._ejecutar(modelo, metodo, args, kwargs, reintento=False)
            # El texto de Odoo puede ser largo (traceback): se recorta.
            raise ErrorOdoo(f'Odoo rechazo la consulta sobre {modelo}: {texto[-300:]}') from None
        except (OSError, xmlrpc.client.Error) as exc:
            raise ErrorOdoo(f'Odoo no responde ({type(exc).__name__}).') from None

    # --- API asincrona (XML-RPC es bloqueante: se ejecuta en un hilo) ---
    async def search_read(self, modelo, dominio, campos, limit=None, order=None):
        kwargs = {'fields': campos}
        if limit:
            kwargs['limit'] = limit
        if order:
            kwargs['order'] = order
        return await asyncio.to_thread(self._ejecutar, modelo, 'search_read', [dominio], kwargs)

    async def read_group(self, modelo, dominio, campos, agrupar, orden=None, limit=None, contexto=None):
        kwargs = {'lazy': False}
        if contexto:
            kwargs['context'] = contexto
        if orden:
            kwargs['orderby'] = orden
        if limit:
            kwargs['limit'] = limit
        return await asyncio.to_thread(self._ejecutar, modelo, 'read_group', [dominio, campos, agrupar], kwargs)

    async def search_count(self, modelo, dominio):
        return await asyncio.to_thread(self._ejecutar, modelo, 'search_count', [dominio])

    # --- Inicio de sesion de personas (no usa la cuenta de servicio para autenticar) ---
    async def autenticar_persona(self, login, clave):
        return await asyncio.to_thread(self._autenticar, login, clave)

    def _como_persona(self, uid, clave, modelo, metodo, args, kwargs=None):
        """Llamada con las credenciales de la propia persona (solo has_group y leer su propio usuario)."""
        if (modelo, metodo) not in (('res.users', 'has_group'), ('res.users', 'read')):
            raise ErrorOdoo(f'Operacion no permitida: {metodo}')
        try:
            return self._proxy('object').execute_kw(self.db, uid, clave, modelo, metodo, args, kwargs or {})
        except xmlrpc.client.Fault as exc:
            raise ErrorOdoo(f'Odoo rechazo la consulta sobre {modelo}: {str(exc.faultString)[-300:]}') from None
        except (OSError, xmlrpc.client.Error) as exc:
            raise ErrorOdoo(f'Odoo no responde ({type(exc).__name__}).') from None

    async def datos_admin(self, uid, grupo_xmlid, clave=None):
        """Nombre y login del usuario si pertenece al grupo de administradores; None si no.

        Con `clave` (inicio de sesión) se pregunta a Odoo con las credenciales de la propia persona: así la cuenta de
        servicio puede ser de solo lectura (ir.model.data solo lo leen los administradores de permisos)."""
        if clave is not None:
            if not await asyncio.to_thread(self._como_persona, uid, clave, 'res.users', 'has_group', [grupo_xmlid]):
                return None
            filas = await asyncio.to_thread(self._como_persona, uid, clave, 'res.users', 'read', [[uid]],
                                            {'fields': ['name', 'login']})
            return {'name': filas[0]['name'], 'login': filas[0]['login']} if filas else None
        modulo, nombre = grupo_xmlid.split('.', 1)
        grupo = await self.search_read('ir.model.data', [('module', '=', modulo), ('name', '=', nombre),
                                                         ('model', '=', 'res.groups')], ['res_id'], limit=1)
        if not grupo:
            raise ErrorOdoo(f'No existe el grupo {grupo_xmlid} en Odoo.')
        usuarios = await self.search_read('res.users', [('id', '=', uid), ('groups_id', 'in', [grupo[0]['res_id']])],
                                          ['name', 'login'], limit=1)
        return usuarios[0] if usuarios else None
