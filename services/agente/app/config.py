"""Configuracion del servicio del asistente (solo variables de entorno; nada de secretos en el codigo)."""
import os
from dataclasses import dataclass


def _bool(nombre, defecto):
    valor = os.environ.get(nombre)
    if valor is None or valor.strip() == '':
        return defecto
    return valor.strip().lower() in ('1', 'true', 'si', 'sí', 'yes')


@dataclass(frozen=True)
class Config:
    # Odoo: la cuenta de servicio solo se usa para LEER (search_read / read_group) en las herramientas.
    odoo_url: str
    odoo_db: str
    odoo_user: str
    odoo_password: str
    odoo_respaldo: tuple  # (usuario, clave) de reserva si la cuenta de solo lectura no inicia sesión
    grupo_admin: str
    # OpenAI (GPT)
    modelo: str
    esfuerzo: str
    max_vueltas: int
    # Sesion web
    session_secret: str
    cookie_segura: bool
    sesion_horas: int
    zona_horaria: str


def cargar():
    secreto = (os.environ.get('AGENTE_SESSION_SECRET') or '').strip()
    if len(secreto) < 32:
        raise RuntimeError('AGENTE_SESSION_SECRET falta o es corta (minimo 32 caracteres): '
                           'genere una con `openssl rand -hex 32`.')
    # Cuenta de servicio: la de solo lectura del asistente si está configurada (odoo-init la crea); si no, la de
    # siempre (ODOO_USER, normalmente admin).
    clave_lectura = (os.environ.get('AGENTE_ODOO_PASSWORD') or '').strip()
    respaldo = (os.environ.get('ODOO_USER') or 'admin',
                (os.environ.get('ODOO_PASSWORD') or os.environ.get('ODOO_ADMIN_PASSWORD') or '').strip())
    if clave_lectura:
        usuario_odoo, clave_odoo = os.environ.get('AGENTE_ODOO_USER') or 'asistente.lectura', clave_lectura
    else:
        usuario_odoo, clave_odoo = respaldo
    return Config(
        odoo_url=(os.environ.get('ODOO_URL') or 'http://odoo:8069').rstrip('/'),
        odoo_db=os.environ.get('ODOO_DB') or 'logistica_dev',
        odoo_user=usuario_odoo,
        odoo_password=clave_odoo,
        odoo_respaldo=respaldo,
        grupo_admin=os.environ.get('AGENTE_GRUPO_ADMIN') or 'base.group_system',
        modelo=os.environ.get('AGENTE_MODELO') or 'gpt-6.1-sol',
        # none | minimal | low | medium | high | xhigh | max (según el modelo). Vacío = no se envía.
        esfuerzo=(os.environ.get('AGENTE_ESFUERZO', 'medium') or '').strip(),
        max_vueltas=int(os.environ.get('AGENTE_MAX_VUELTAS') or 12),
        session_secret=secreto,
        cookie_segura=_bool('AGENTE_COOKIE_SEGURA', True),
        sesion_horas=int(os.environ.get('AGENTE_SESION_HORAS') or 8),
        zona_horaria=os.environ.get('AGENTE_ZONA_HORARIA') or 'America/Guayaquil',
    )
