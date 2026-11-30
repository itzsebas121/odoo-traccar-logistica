"""Exportación de resultados a Excel (.xlsx, una hoja por tabla) o CSV. Los valores van crudos (números como
números) con formato de celda, para que se puedan trabajar en la planilla."""
import csv
import io
import re

from .reportes import ErrorReporte, _elegir, _escalar, _etiqueta, _formato_auto

MAX_FILAS_EXPORTAR = 5000
FORMATO_EXCEL = {'dinero': '#,##0.00', 'numero': '#,##0.00', 'entero': '#,##0', 'porcentaje': '0.0"%"',
                 'fecha': '@', 'texto': '@'}


def tabla_cruda(datos, campo=None, columnas=None, limite=MAX_FILAS_EXPORTAR):
    """Resultado de una herramienta → (encabezados, formatos, filas con valores crudos)."""
    objeto = _elegir(datos, campo)
    pedidas = columnas or []
    if isinstance(objeto, dict):
        escalares = {k: v for k, v in objeto.items() if _escalar(v)}
        if not escalares:
            raise ErrorReporte(f'«{campo or "resultado"}» no tiene valores simples; elige una lista con campo '
                               f'(opciones: {", ".join(k for k, v in objeto.items() if isinstance(v, list))})')
        claves = [c.clave for c in pedidas] or list(escalares)
        faltan = [c for c in claves if c not in escalares]
        if faltan:
            raise ErrorReporte(f'no existen {", ".join(faltan)}; disponibles: {", ".join(escalares)}')
        etiquetas = {c.clave: c.etiqueta for c in pedidas if c.etiqueta}
        return (['Indicador', 'Valor'], ['texto', 'auto'],
                [[etiquetas.get(c) or _etiqueta(c), escalares[c]] for c in claves])
    if not isinstance(objeto, list):
        raise ErrorReporte(f'«{campo}» no es una lista ni un objeto')
    filas = [f for f in objeto if isinstance(f, dict)][:limite]
    disponibles = []
    for f in filas:
        for k, v in f.items():
            if k not in disponibles and _escalar(v):
                disponibles.append(k)
    claves = [c.clave for c in pedidas] or disponibles
    faltan = [c for c in claves if c not in disponibles] if filas else []
    if faltan:
        raise ErrorReporte(f'no existen las columnas {", ".join(faltan)}; disponibles: {", ".join(disponibles)}')
    por_clave = {c.clave: c for c in pedidas}
    encabezados, formatos = [], []
    for c in claves:
        p = por_clave.get(c)
        encabezados.append(p.etiqueta if p and p.etiqueta else _etiqueta(c))
        formatos.append(p.formato if p and p.formato != 'auto' else _formato_auto(c, [f.get(c) for f in filas]))
    return encabezados, formatos, [[f.get(c) for c in claves] for f in filas]


def _nombre_hoja(titulo, usados):
    base = re.sub(r'[\[\]:*?/\\]', ' ', titulo).strip()[:28] or 'Hoja'
    nombre, n = base, 2
    while nombre.lower() in usados:
        nombre = f'{base[:25]} {n}'
        n += 1
    usados.add(nombre.lower())
    return nombre


def xlsx(hojas, titulo, autor):
    """hojas: lista de (titulo, encabezados, formatos, filas). Devuelve los bytes del .xlsx."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    libro = Workbook()
    libro.remove(libro.active)
    libro.properties.title = titulo
    libro.properties.creator = autor
    usados = set()
    cabecera = Font(bold=True, color='FFFFFF')
    relleno = PatternFill('solid', fgColor='1F2430')
    for nombre, encabezados, formatos, filas in hojas:
        hoja = libro.create_sheet(_nombre_hoja(nombre, usados))
        hoja.append(encabezados)
        for celda in hoja[1]:
            celda.font, celda.fill = cabecera, relleno
            celda.alignment = Alignment(vertical='center')
        for fila in filas:
            hoja.append([v if not isinstance(v, bool) else ('Sí' if v else 'No') for v in fila])
        for j, fmt in enumerate(formatos, start=1):
            letra = get_column_letter(j)
            if fmt in FORMATO_EXCEL and fmt not in ('texto', 'fecha', 'auto'):
                for celda in hoja[letra][1:]:
                    if isinstance(celda.value, (int, float)):
                        celda.number_format = FORMATO_EXCEL[fmt]
            largo = max([len(str(encabezados[j - 1]))] + [len(str(f[j - 1])) for f in filas[:200] if f[j - 1] is not None])
            hoja.column_dimensions[letra].width = min(max(10, largo + 2), 50)
        hoja.freeze_panes = 'A2'
        if filas:
            hoja.auto_filter.ref = hoja.dimensions
    salida = io.BytesIO()
    libro.save(salida)
    return salida.getvalue()


def csv_bytes(encabezados, filas):
    """CSV con BOM y punto y coma: Excel en español lo abre bien con doble clic."""
    salida = io.StringIO()
    escritor = csv.writer(salida, delimiter=';')
    escritor.writerow(encabezados)
    for fila in filas:
        escritor.writerow(['' if v is None else (str(v).replace('.', ',') if isinstance(v, float) else v)
                           for v in fila])
    return ('﻿' + salida.getvalue()).encode('utf-8')
