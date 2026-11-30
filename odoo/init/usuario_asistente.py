# -*- coding: utf-8 -*-
"""Crea o actualiza el usuario de solo lectura con el que el asistente consulta Odoo.

Se ejecuta dentro de `odoo shell` (lo llama odoo-init.sh en cada arranque; `env` ya existe):
    odoo shell -d <base> --no-http < usuario_asistente.py

Sin AGENTE_ODOO_PASSWORD no hace nada (el asistente sigue usando ODOO_USER). El usuario es interno pero sin permisos
de administración: lee ventas (todas), contabilidad (solo lectura), flota y los modelos de logística. El asistente
además solo llama a métodos de lectura. La clave nunca se imprime.
"""
import os

LOGIN = (os.environ.get('AGENTE_ODOO_USER') or 'asistente.lectura').strip()
CLAVE = (os.environ.get('AGENTE_ODOO_PASSWORD') or '').strip()
GRUPOS = [
    'base.group_user',                               # usuario interno: lee logística, flota y GPS
    'sales_team.group_sale_salesman_all_leads',      # ventas: todos los pedidos (no solo los propios)
    'account.group_account_readonly',                # contabilidad: solo lectura (facturas)
    # flota: el grupo «usuario» solo ve el vehiculo propio; el de gestor ve toda la flota. Igual el
    # asistente solo puede llamar a metodos de lectura (ClienteOdoo rechaza cualquier escritura).
    'fleet.fleet_group_manager',
]


def principal():
    if not CLAVE or CLAVE.startswith('CAMBIAR_'):
        print('usuario_asistente: AGENTE_ODOO_PASSWORD vacia; el asistente usa ODOO_USER.')
        return
    grupos = [env.ref(x, raise_if_not_found=False) for x in GRUPOS]  # noqa: F821 - `env` lo da odoo shell
    grupos = [g.id for g in grupos if g]
    Usuarios = env['res.users'].with_context(active_test=False, no_reset_password=True)  # noqa: F821
    usuario = Usuarios.search([('login', '=', LOGIN)], limit=1)
    valores = {'name': 'Asistente (solo lectura)', 'active': True, 'groups_id': [(6, 0, grupos)],
               'tz': 'America/Guayaquil', 'lang': 'es_EC' if env['res.lang']._lang_get('es_EC') else 'en_US'}  # noqa: F821
    if usuario:
        usuario.write(valores)
        accion = 'actualizado'
    else:
        usuario = Usuarios.create(dict(valores, login=LOGIN))
        accion = 'creado'
    # Solo se cambia la clave si no coincide (cambiarla cierra las sesiones del usuario).
    try:
        usuario.with_user(usuario)._check_credentials(CLAVE, {'interactive': False})
    except Exception:  # noqa: BLE001 - AccessDenied: la clave guardada es otra
        usuario.password = CLAVE
    env.cr.commit()  # noqa: F821
    print(f'usuario_asistente: {LOGIN} {accion} con {len(grupos)} grupos de lectura.')


principal()
