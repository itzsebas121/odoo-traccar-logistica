"""Reportes PDF del asistente.

`preparar_consulta` convierte el resultado real de una herramienta en una tabla, tarjetas de indicadores o un gráfico
(con mensajes de error que el modelo puede corregir). `construir_pdf` arma el documento con reportlab y dibuja los
gráficos con matplotlib. `Almacen` guarda cada PDF en disco, separado por usuario, y lo borra pasados unos días.
"""
import io
import json
import logging
import re
import secrets
import time
import unicodedata
from datetime import datetime
from html import escape
from pathlib import Path
from zoneinfo import ZoneInfo

_logger = logging.getLogger(__name__)

MAX_FILAS = 200
MAX_COLUMNAS = 10
MAX_PAGINAS = 40
DIAS_RETENCION = 7
ID_VALIDO = re.compile(r'^[A-Za-z0-9_-]{16,40}$')

# Paleta de la marca (la misma del tablero, en sRGB).
TINTA = '#1f2430'
TENUE = '#6b7280'
SENAL = '#e0702c'
FONDO_SUAVE = '#f6f1ea'
LINEA = '#e3ddd4'
SERIES = ['#e0702c', '#3b5079', '#3d9a8e', '#d4a845', '#7b6b8a', '#9aa5b1']

PALABRAS_DINERO = ('importe', 'total', 'monto', 'facturado', 'vendido_neto', 'ticket', 'subtotal', 'sin_impuestos')
PALABRAS_PCT = ('_pct', 'pct_', 'porcentaje', 'participacion', 'variacion')
PALABRAS_ENTERO = ('pedidos', 'cantidad', 'entregas', 'rutas', 'lineas', 'paradas', 'corridas', 'entregadas',
                   'pendientes', 'no_entregadas', 'facturas', 'filas_', 'rechazados', 'cargados', 'validos',
                   'duplicados', 'entrada', 'transformados', 'omitidos')


class ErrorReporte(ValueError):
    """La sección no se puede armar con ese resultado; el mensaje dice qué corregir."""


# ------------------------------------------------------------------ datos → bloque
def _escalar(valor):
    return valor is None or isinstance(valor, (str, int, float, bool))


def _seguir_ruta(datos, ruta):
    actual = datos
    for parte in ruta.split('.'):
        if isinstance(actual, dict) and parte in actual:
            actual = actual[parte]
        elif isinstance(actual, list) and parte.isdigit() and int(parte) < len(actual):
            actual = actual[int(parte)]
        else:
            disponibles = sorted(actual.keys()) if isinstance(actual, dict) else []
            raise ErrorReporte(f'el campo «{ruta}» no existe en el resultado; campos disponibles: '
                               f'{", ".join(disponibles) or "(ninguno)"}')
    return actual


def _elegir(datos, campo):
    if campo:
        return _seguir_ruta(datos, campo)
    for valor in datos.values():
        if isinstance(valor, list) and valor and isinstance(valor[0], dict):
            return valor
    return datos


def _formato_auto(clave, valores):
    k = clave.lower()
    numericos = [v for v in valores if isinstance(v, (int, float)) and not isinstance(v, bool)]
    if not numericos:
        if any(isinstance(v, str) and re.match(r'^\d{4}-\d{2}-\d{2}', v) for v in valores):
            return 'fecha'
        return 'texto'
    if any(p in k for p in PALABRAS_PCT):
        return 'porcentaje'
    if any(p in k for p in PALABRAS_DINERO):
        return 'dinero'
    if any(p in k for p in PALABRAS_ENTERO) and all(float(v).is_integer() for v in numericos):
        return 'entero'
    return 'numero'


def _etiqueta(clave):
    texto = clave.replace('_', ' ').strip()
    return texto[:1].upper() + texto[1:]


def formatear(valor, formato):
    if valor is None or valor == '':
        return '—'
    if isinstance(valor, bool):
        return 'Sí' if valor else 'No'
    if formato in ('numero', 'entero', 'dinero', 'porcentaje') and isinstance(valor, (int, float)):
        if formato == 'entero':
            return f'{round(valor):,}'
        if formato == 'dinero':
            return f'$ {valor:,.2f}'
        if formato == 'porcentaje':
            return f'{valor:,.1f} %'
        return f'{valor:,.2f}' if not float(valor).is_integer() else f'{int(valor):,}'
    if formato == 'fecha' and isinstance(valor, str):
        return valor[:16].replace('T', ' ') if len(valor) > 10 else valor
    return str(valor)


def preparar_consulta(seccion, datos):
    """Sección «consulta» + resultado real de la herramienta → bloque listo para dibujar."""
    objeto = _elegir(datos, seccion.campo)
    pedidas = seccion.columnas or []
    if isinstance(objeto, dict):
        escalares = {k: v for k, v in objeto.items() if _escalar(v)}
        if not escalares:
            raise ErrorReporte(f'«{seccion.campo or "resultado"}» no tiene valores simples; elige una lista con '
                               f'campo (opciones: {", ".join(k for k, v in objeto.items() if isinstance(v, list))})')
        claves = [c.clave for c in pedidas] or list(escalares)[:12]
        faltan = [c for c in claves if c not in escalares]
        if faltan:
            raise ErrorReporte(f'no existen {", ".join(faltan)}; disponibles: {", ".join(escalares)}')
        formatos = {c.clave: c.formato for c in pedidas}
        etiquetas = {c.clave: c.etiqueta for c in pedidas if c.etiqueta}
        items = []
        for c in claves:
            fmt = formatos.get(c, 'auto')
            fmt = _formato_auto(c, [escalares[c]]) if fmt == 'auto' else fmt
            items.append({'etiqueta': etiquetas.get(c) or _etiqueta(c), 'valor': formatear(escalares[c], fmt)})
        if seccion.vista in ('barras', 'lineas', 'torta'):
            raise ErrorReporte(f'«{seccion.campo or "resultado"}» es un objeto, no una lista: usa vista kpis o tabla, '
                               'o elige una lista con campo')
        if seccion.vista == 'kpis':
            return {'tipo': 'kpis', 'titulo': seccion.titulo, 'items': items, 'nota': seccion.nota}
        return {'tipo': 'tabla', 'titulo': seccion.titulo, 'nota': seccion.nota,
                'columnas': [{'etiqueta': 'Indicador', 'alinear': 'izq'}, {'etiqueta': 'Valor', 'alinear': 'der'}],
                'filas': [[i['etiqueta'], i['valor']] for i in items], 'total_filas': len(items)}

    if not isinstance(objeto, list):
        raise ErrorReporte(f'«{seccion.campo}» no es una lista ni un objeto')
    filas = [f for f in objeto if isinstance(f, dict)]
    if not filas:
        return {'tipo': 'vacio', 'titulo': seccion.titulo,
                'texto': 'Sin datos para este periodo y filtros.', 'nota': seccion.nota}
    disponibles = []
    for f in filas:
        for k, v in f.items():
            if k not in disponibles and _escalar(v):
                disponibles.append(k)

    if seccion.vista in ('barras', 'lineas', 'torta'):
        eje_x = seccion.eje_x or next((k for k in disponibles if _formato_auto(k, [f.get(k) for f in filas])
                                       in ('texto', 'fecha')), None)
        numericas = [k for k in disponibles if _formato_auto(k, [f.get(k) for f in filas]) not in ('texto', 'fecha')
                     and not k.endswith('_sk') and not k.endswith('_id')]
        eje_y = seccion.eje_y or numericas[:1]
        faltan = [c for c in [eje_x, *eje_y] if c not in disponibles]
        if not eje_x or not eje_y or faltan:
            raise ErrorReporte(f'para el gráfico indica eje_x y eje_y con campos existentes; disponibles: '
                               f'{", ".join(disponibles)}')
        if seccion.vista == 'torta' and len(eje_y) != 1:
            raise ErrorReporte('un gráfico de torta lleva un solo campo en eje_y')
        usadas = filas[:seccion.limite]
        series = []
        for y in eje_y:
            valores = []
            for f in usadas:
                v = f.get(y)
                if v is not None and not isinstance(v, (int, float)):
                    raise ErrorReporte(f'«{y}» no es numérico; numéricos disponibles: {", ".join(numericas)}')
                valores.append(v)
            series.append({'nombre': _etiqueta(y), 'valores': valores})
        fmt_x = _formato_auto(eje_x, [f.get(eje_x) for f in usadas])
        return {'tipo': 'grafico', 'titulo': seccion.titulo, 'nota': seccion.nota, 'vista': seccion.vista,
                'etiquetas': [formatear(f.get(eje_x), fmt_x) for f in usadas], 'series': series,
                'formato_y': _formato_auto(eje_y[0], series[0]['valores'])}

    if seccion.vista == 'kpis':
        raise ErrorReporte('kpis necesita un objeto (por ejemplo campo "kpi"), no una lista; usa vista tabla')
    claves = [c.clave for c in pedidas] or [k for k in disponibles if not k.endswith('_sk')][:7]
    faltan = [c for c in claves if c not in disponibles]
    if faltan:
        raise ErrorReporte(f'no existen las columnas {", ".join(faltan)}; disponibles: {", ".join(disponibles)}')
    claves = claves[:MAX_COLUMNAS]
    pedidas_por_clave = {c.clave: c for c in pedidas}
    usadas = filas[:min(seccion.limite, MAX_FILAS)]
    columnas = []
    formatos = []
    for c in claves:
        p = pedidas_por_clave.get(c)
        fmt = p.formato if p and p.formato != 'auto' else _formato_auto(c, [f.get(c) for f in usadas])
        formatos.append(fmt)
        columnas.append({'etiqueta': (p.etiqueta if p and p.etiqueta else _etiqueta(c)),
                         'alinear': 'der' if fmt in ('numero', 'entero', 'dinero', 'porcentaje') else 'izq'})
    return {'tipo': 'tabla', 'titulo': seccion.titulo, 'nota': seccion.nota, 'columnas': columnas,
            'filas': [[formatear(f.get(c), fmt) for c, fmt in zip(claves, formatos)] for f in usadas],
            'total_filas': len(filas)}


# ------------------------------------------------------------------ Markdown mínimo → reportlab
def _en_linea(texto):
    """**negrita**, *cursiva* y `código` → mini-marcado de reportlab (el resto, escapado)."""
    t = escape(texto, quote=False)
    t = re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', t)
    t = re.sub(r'(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])', r'<i>\1</i>', t)
    t = re.sub(r'`([^`]+)`', lambda m: f'<font face="{_MONO}">{m.group(1)}</font>', t)
    return t


def _tabla_markdown(lineas):
    filas = []
    for linea in lineas:
        celdas = [c.strip() for c in linea.strip().strip('|').split('|')]
        if all(re.fullmatch(r':?-{2,}:?', c) for c in celdas if c):
            continue
        filas.append(celdas)
    return filas


def markdown_a_bloques(texto):
    """Lista de (tipo, contenido): parrafo, h1, h2, h3, vineta, numero, tabla, regla."""
    bloques, parrafo = [], []
    lineas = texto.replace('\r\n', '\n').split('\n')

    def cerrar():
        if parrafo:
            bloques.append(('parrafo', ' '.join(parrafo)))
            parrafo.clear()
    i = 0
    while i < len(lineas):
        linea = lineas[i].rstrip()
        s = linea.strip()
        if not s:
            cerrar()
        elif s.startswith('|'):
            cerrar()
            grupo = []
            while i < len(lineas) and lineas[i].strip().startswith('|'):
                grupo.append(lineas[i])
                i += 1
            bloques.append(('tabla', _tabla_markdown(grupo)))
            continue
        elif m := re.match(r'^(#{1,4})\s+(.*)$', s):
            cerrar()
            bloques.append((('h1', 'h2', 'h3', 'h3')[len(m.group(1)) - 1], m.group(2)))
        elif re.match(r'^[-*_]{3,}$', s):
            cerrar()
            bloques.append(('regla', ''))
        elif m := re.match(r'^[-*•]\s+(.*)$', s):
            cerrar()
            bloques.append(('vineta', m.group(1)))
        elif m := re.match(r'^(\d+)[.)]\s+(.*)$', s):
            cerrar()
            bloques.append(('numero', (m.group(1), m.group(2))))
        elif s.startswith('>'):
            cerrar()
            bloques.append(('cita', s.lstrip('> ')))
        else:
            parrafo.append(s)
        i += 1
    cerrar()
    return bloques


# ------------------------------------------------------------------ PDF
def _grafico_png(bloque):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from matplotlib.ticker import FuncFormatter, MaxNLocator

    etiquetas = bloque['etiquetas']
    series = bloque['series']
    vista = bloque['vista']
    fig, ax = plt.subplots(figsize=(7.2, 3.4 if vista != 'torta' else 3.6), dpi=200)
    plt.rcParams.update({'font.size': 8, 'font.family': 'DejaVu Sans'})
    if vista == 'torta':
        valores = [v or 0 for v in series[0]['valores']]
        ax.pie(valores, labels=None, colors=SERIES * (len(valores) // len(SERIES) + 1),
               startangle=90, counterclock=False, wedgeprops={'linewidth': 1, 'edgecolor': 'white'},
               autopct=lambda p: f'{p:.0f}%' if p >= 4 else '', pctdistance=0.75,
               textprops={'color': 'white', 'fontsize': 7, 'weight': 'bold'})
        ax.legend(etiquetas, loc='center left', bbox_to_anchor=(1, 0.5), frameon=False, fontsize=7)
        ax.axis('equal')
    else:
        x = list(range(len(etiquetas)))
        n = len(series)
        if len(x) < 3:
            vista = 'barras'  # una línea con uno o dos puntos no dice nada: se dibujan barras
        for j, s in enumerate(series):
            color = SERIES[j % len(SERIES)]
            valores = [float('nan') if v is None else v for v in s['valores']]
            if vista == 'barras':
                ancho = (0.8 if len(x) > 4 else 0.55) / n
                ax.bar([i - ancho * n / 2 + ancho * (j + 0.5) for i in x], valores, width=ancho * 0.92, color=color,
                       label=s['nombre'])
            else:
                ax.plot(x, valores, color=color, linewidth=1.8, marker='o' if len(x) <= 31 else None, markersize=2.5,
                        label=s['nombre'])
        if len(x) <= 2:
            ax.set_xlim(-1.5, len(x) + 0.5)  # barras angostas aunque haya un solo valor
        paso = max(1, len(etiquetas) // 14)
        ax.set_xticks(x[::paso])
        ax.set_xticklabels([e[:18] for e in etiquetas[::paso]], rotation=35 if len(etiquetas) > 6 else 0,
                           ha='right' if len(etiquetas) > 6 else 'center')
        fmt = bloque.get('formato_y')
        todos = [v for s in series for v in s['valores'] if v is not None]
        if todos and min(todos) >= 0:
            ax.set_ylim(bottom=0)
        ax.yaxis.set_major_locator(MaxNLocator(nbins=6))
        bajo, alto = ax.get_ylim()
        dec = 0 if alto - bajo >= 10 else (1 if alto - bajo >= 1 else 2)  # sin etiquetas repetidas en rangos chicos
        ax.yaxis.set_major_formatter(FuncFormatter(
            lambda v, _p: f'${v:,.{dec}f}' if fmt == 'dinero' else (f'{v:.{dec}f}%' if fmt == 'porcentaje'
                                                                       else f'{v:,.{dec}f}')))
        for lado in ('top', 'right'):
            ax.spines[lado].set_visible(False)
        for lado in ('left', 'bottom'):
            ax.spines[lado].set_color(LINEA)
        ax.tick_params(colors=TENUE, labelsize=7)
        ax.grid(axis='y', color=LINEA, linewidth=0.6)
        ax.set_axisbelow(True)
        if n > 1:
            ax.legend(frameon=False, fontsize=7, loc='upper left')
    fig.tight_layout()
    salida = io.BytesIO()
    fig.savefig(salida, format='png', facecolor='white')
    plt.close(fig)
    salida.seek(0)
    return salida


_FUENTES = None
_MONO = 'Courier'


def _fuentes():
    """DejaVu Sans (la que trae matplotlib): cubre tildes, ñ y símbolos. Si falta, Helvetica."""
    global _FUENTES, _MONO
    if _FUENTES is None:
        try:
            import matplotlib
            from reportlab.lib.fonts import addMapping
            from reportlab.pdfbase import pdfmetrics
            from reportlab.pdfbase.ttfonts import TTFont
            carpeta = Path(matplotlib.get_data_path()) / 'fonts' / 'ttf'
            for nombre, archivo in (('DejaVu', 'DejaVuSans.ttf'), ('DejaVu-Bold', 'DejaVuSans-Bold.ttf'),
                                    ('DejaVu-Oblique', 'DejaVuSans-Oblique.ttf'),
                                    ('DejaVu-BoldOblique', 'DejaVuSans-BoldOblique.ttf'),
                                    ('DejaVuMono', 'DejaVuSansMono.ttf')):
                pdfmetrics.registerFont(TTFont(nombre, str(carpeta / archivo)))
            addMapping('DejaVu', 0, 0, 'DejaVu')
            addMapping('DejaVu', 1, 0, 'DejaVu-Bold')
            addMapping('DejaVu', 0, 1, 'DejaVu-Oblique')
            addMapping('DejaVu', 1, 1, 'DejaVu-BoldOblique')
            _FUENTES, _MONO = ('DejaVu', 'DejaVu-Bold'), 'DejaVuMono'
        except Exception:  # noqa: BLE001
            _logger.warning('reporte_sin_fuente_dejavu: se usa Helvetica')
            _FUENTES = ('Helvetica', 'Helvetica-Bold')
    return _FUENTES


def construir_pdf(titulo, subtitulo, bloques, autor, generado):
    """Devuelve (bytes del PDF, páginas)."""
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_RIGHT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.platypus import (CondPageBreak, Image, KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table,
                                    TableStyle)

    normal, negrita = _fuentes()

    tinta, tenue, senal = colors.HexColor(TINTA), colors.HexColor(TENUE), colors.HexColor(SENAL)
    suave, linea = colors.HexColor(FONDO_SUAVE), colors.HexColor(LINEA)
    base = ParagraphStyle('base', fontName=normal, fontSize=9.5, leading=13.5, textColor=tinta)
    e = {
        'titulo': ParagraphStyle('titulo', parent=base, fontName=negrita, fontSize=20, leading=24),
        'subtitulo': ParagraphStyle('subtitulo', parent=base, fontSize=11, textColor=tenue, leading=15),
        'meta': ParagraphStyle('meta', parent=base, fontSize=8, textColor=tenue),
        'h1': ParagraphStyle('h1', parent=base, fontName=negrita, fontSize=13.5, leading=17, spaceBefore=12,
                             spaceAfter=5),
        'h2': ParagraphStyle('h2', parent=base, fontName=negrita, fontSize=11.5, leading=15, spaceBefore=9,
                             spaceAfter=4),
        'h3': ParagraphStyle('h3', parent=base, fontName=negrita, fontSize=9.5, leading=13, spaceBefore=6,
                             spaceAfter=3, textColor=tenue),
        'parrafo': ParagraphStyle('parrafo', parent=base, spaceAfter=5),
        'vineta': ParagraphStyle('vineta', parent=base, leftIndent=13, bulletIndent=2, spaceAfter=3,
                                 bulletColor=senal),
        'cita': ParagraphStyle('cita', parent=base, textColor=tenue, leftIndent=10, borderPadding=(2, 0, 2, 6)),
        'nota': ParagraphStyle('nota', parent=base, fontSize=7.5, leading=10, textColor=tenue, spaceBefore=3),
        'celda': ParagraphStyle('celda', parent=base, fontSize=8, leading=10.5),
        'celda_der': ParagraphStyle('celda_der', parent=base, fontSize=8, leading=10.5, alignment=TA_RIGHT),
        'cabecera': ParagraphStyle('cabecera', parent=base, fontName=negrita, fontSize=7, leading=9,
                                   textColor=tenue),
        'cabecera_der': ParagraphStyle('cabecera_der', parent=base, fontName=negrita, fontSize=7, leading=9,
                                       textColor=tenue, alignment=TA_RIGHT),
        'kpi_valor': ParagraphStyle('kpi_valor', parent=base, fontName=negrita, fontSize=14, leading=17),
        'kpi_etiqueta': ParagraphStyle('kpi_etiqueta', parent=base, fontSize=7, leading=9, textColor=tenue),
    }
    ancho = A4[0] - 3.6 * cm

    def tabla(columnas, filas, estilo_cabecera=True):
        der = [c.get('alinear') == 'der' for c in columnas]
        datos = [[Paragraph(_en_linea(str(c['etiqueta'])).upper(), e['cabecera_der' if d else 'cabecera'])
                  for c, d in zip(columnas, der)]]
        for fila in filas:
            datos.append([Paragraph(_en_linea(str(v)), e['celda_der' if d else 'celda'])
                          for v, d in zip(fila, der)])
        # ancho por columna según el texto más largo (acotado)
        largos = [max([len(str(c['etiqueta']))] + [len(str(f[i])) for f in filas if i < len(f)]) for i, c in
                  enumerate(columnas)]
        pesos = [min(max(n, 6), 40) for n in largos]
        anchos = [ancho * p / sum(pesos) for p in pesos]
        t = Table(datos, colWidths=anchos, repeatRows=1, hAlign='LEFT')
        estilo = [('LINEBELOW', (0, 0), (-1, 0), 0.8, tinta), ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                  ('TOPPADDING', (0, 0), (-1, -1), 3.5), ('BOTTOMPADDING', (0, 0), (-1, -1), 3.5),
                  ('LEFTPADDING', (0, 0), (-1, -1), 4), ('RIGHTPADDING', (0, 0), (-1, -1), 4)]
        for r in range(1, len(datos)):
            estilo.append(('LINEBELOW', (0, r), (-1, r), 0.3, linea))
            if r % 2 == 0:
                estilo.append(('BACKGROUND', (0, r), (-1, r), suave))
        t.setStyle(TableStyle(estilo))
        return t

    def kpis(items):
        celdas = [[Paragraph(_en_linea(i['valor']), e['kpi_valor']),
                   Spacer(1, 2), Paragraph(_en_linea(i['etiqueta']).upper(), e['kpi_etiqueta'])] for i in items]
        por_fila = 4 if len(items) != 3 else 3
        filas = [celdas[k:k + por_fila] for k in range(0, len(celdas), por_fila)]
        filas[-1] += [''] * (por_fila - len(filas[-1]))
        t = Table(filas, colWidths=[ancho / por_fila] * por_fila, hAlign='LEFT')
        t.setStyle(TableStyle([('BACKGROUND', (0, 0), (-1, -1), suave), ('BOX', (0, 0), (-1, -1), 0.5, linea),
                               ('INNERGRID', (0, 0), (-1, -1), 2, colors.white), ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                               ('TOPPADDING', (0, 0), (-1, -1), 8), ('BOTTOMPADDING', (0, 0), (-1, -1), 8),
                               ('LEFTPADDING', (0, 0), (-1, -1), 9)]))
        return t

    def texto_markdown(md):
        salida = []
        for tipo, contenido in markdown_a_bloques(md):
            if tipo in ('h1', 'h2', 'h3'):
                salida.append(Paragraph(_en_linea(contenido), e[tipo]))
            elif tipo == 'parrafo':
                salida.append(Paragraph(_en_linea(contenido), e['parrafo']))
            elif tipo == 'cita':
                salida.append(Paragraph(_en_linea(contenido), e['cita']))
            elif tipo == 'regla':
                salida.append(Spacer(1, 6))
            elif tipo == 'vineta':
                salida.append(Paragraph(_en_linea(contenido), e['vineta'], bulletText='•'))
            elif tipo == 'numero':
                salida.append(Paragraph(f'<b>{escape(contenido[0])}.</b>&nbsp;&nbsp;{_en_linea(contenido[1])}',
                                        ParagraphStyle('num', parent=e['parrafo'], leftIndent=14, firstLineIndent=-14)))
            elif tipo == 'tabla' and contenido:
                cab, *resto = contenido
                columnas = [{'etiqueta': c, 'alinear': 'izq'} for c in cab]
                resto = [(f + [''] * len(cab))[:len(cab)] for f in resto]
                salida += [tabla(columnas, resto), Spacer(1, 6)]
        return salida

    historia = [
        Paragraph('BITÁCORA · REPORTE', ParagraphStyle('marca', parent=e['meta'], textColor=senal,
                                                        fontName=negrita, fontSize=8)),
        Spacer(1, 4), Paragraph(_en_linea(titulo), e['titulo']),
    ]
    if subtitulo:
        historia.append(Paragraph(_en_linea(subtitulo), e['subtitulo']))
    historia += [Spacer(1, 4), Paragraph(f'Generado el {escape(generado)} · {escape(autor)}', e['meta']),
                 Spacer(1, 6), Table([['']], colWidths=[ancho], rowHeights=[2],
                                     style=[('BACKGROUND', (0, 0), (-1, -1), senal)]), Spacer(1, 8)]

    for b in bloques:
        cabeza = [Paragraph(_en_linea(b['titulo']), e['h1'])] if b.get('titulo') else []
        nota = [Paragraph(_en_linea(b['nota']), e['nota'])] if b.get('nota') else []
        if b['tipo'] == 'texto':
            cuerpo = texto_markdown(b['markdown'])
            historia += cabeza + cuerpo
            continue
        if b['tipo'] == 'vacio':
            historia.append(KeepTogether(cabeza + [Paragraph(escape(b['texto']), e['parrafo'])] + nota))
        elif b['tipo'] == 'kpis':
            historia.append(KeepTogether(cabeza + [kpis(b['items'])] + nota))
        elif b['tipo'] == 'tabla':
            extra = []
            if b['total_filas'] > len(b['filas']):
                extra = [Paragraph(f'Se muestran {len(b["filas"])} de {b["total_filas"]} filas.', e['nota'])]
            historia += [CondPageBreak(4 * cm)] + cabeza + [tabla(b['columnas'], b['filas'])] + extra + nota
        elif b['tipo'] == 'grafico':
            imagen = Image(_grafico_png(b), width=ancho, height=ancho * (3.4 if b['vista'] != 'torta' else 3.6) / 7.2)
            historia.append(KeepTogether(cabeza + [imagen] + nota))
        historia.append(Spacer(1, 8))

    def pie(canvas, doc):
        canvas.saveState()
        canvas.setFont(normal, 7)
        canvas.setFillColor(tenue)
        canvas.setStrokeColor(linea)
        canvas.line(1.8 * cm, 1.4 * cm, A4[0] - 1.8 * cm, 1.4 * cm)
        canvas.drawString(1.8 * cm, 1.0 * cm, f'Bitácora · {titulo[:80]}')
        canvas.drawRightString(A4[0] - 1.8 * cm, 1.0 * cm, f'Página {doc.page}')
        canvas.restoreState()

    salida = io.BytesIO()
    doc = SimpleDocTemplate(salida, pagesize=A4, leftMargin=1.8 * cm, rightMargin=1.8 * cm, topMargin=1.6 * cm,
                            bottomMargin=2.0 * cm, title=titulo, author=autor, subject=subtitulo or titulo,
                            creator='Bitácora · Asistente')
    doc.build(historia, onFirstPage=pie, onLaterPages=pie)
    if doc.page > MAX_PAGINAS:
        raise ErrorReporte(f'el reporte saldría de {doc.page} páginas (máximo {MAX_PAGINAS}); reduce filas o secciones')
    return salida.getvalue(), doc.page


# ------------------------------------------------------------------ almacenamiento
FORMATOS = {'pdf': 'application/pdf', 'csv': 'text/csv; charset=utf-8',
            'xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'}


def _nombre_archivo(titulo, fecha, extension='pdf'):
    base = unicodedata.normalize('NFKD', titulo).encode('ascii', 'ignore').decode()
    base = re.sub(r'[^A-Za-z0-9]+', '-', base).strip('-').lower()[:60] or 'reporte'
    return f'{base}-{fecha}.{extension}'


class Almacen:
    """Archivos por usuario en `<dir>/<uid>/<id>.<formato>` con sus datos en `<id>.json`. Se borran pasados `dias`."""

    def __init__(self, directorio, dias=DIAS_RETENCION):
        self.dir = Path(directorio)
        self.dias = dias

    def _carpeta(self, uid):
        return self.dir / str(int(uid))

    def crear(self, usuario, titulo, subtitulo, bloques, zona):
        """Arma el PDF del reporte y lo guarda."""
        ahora = datetime.now(ZoneInfo(zona))
        contenido, paginas = construir_pdf(titulo, subtitulo, bloques, usuario.get('nombre') or 'Administrador',
                                           ahora.strftime('%d/%m/%Y %H:%M'))
        return self.guardar(usuario, titulo, contenido, 'pdf', zona, paginas=paginas)

    def guardar(self, usuario, titulo, contenido, formato, zona, **extra):
        if formato not in FORMATOS:
            raise ValueError(f'formato no admitido: {formato}')
        uid = int(usuario.get('uid') or 0)
        ahora = datetime.now(ZoneInfo(zona))
        rid = secrets.token_urlsafe(18)
        carpeta = self._carpeta(uid)
        carpeta.mkdir(parents=True, exist_ok=True)
        self.purgar()
        (carpeta / f'{rid}.{formato}').write_bytes(contenido)
        info = {'id': rid, 'formato': formato, 'nombre': _nombre_archivo(titulo, ahora.strftime('%Y-%m-%d'), formato),
                'titulo': titulo, 'bytes': len(contenido), 'creado': time.time(), 'url': f'/api/reportes/{rid}',
                **extra}
        (carpeta / f'{rid}.json').write_text(json.dumps(info, ensure_ascii=False), encoding='utf-8')
        _logger.info('archivo_creado uid=%s id=%s formato=%s bytes=%s', uid, rid, formato, len(contenido))
        return info

    def obtener(self, uid, rid):
        """(ruta del archivo, datos) de ese usuario, o None (un archivo ajeno no existe)."""
        if not ID_VALIDO.match(rid or ''):
            return None
        meta = self._carpeta(uid) / f'{rid}.json'
        if not meta.is_file():
            return None
        info = json.loads(meta.read_text(encoding='utf-8'))
        ruta = self._carpeta(uid) / f"{rid}.{info.get('formato', 'pdf')}"
        if info.get('formato', 'pdf') not in FORMATOS or not ruta.is_file():
            return None
        return ruta, info

    def purgar(self):
        if not self.dir.is_dir():
            return
        corte = time.time() - self.dias * 86400
        for archivo in self.dir.glob('*/*'):
            try:
                if archivo.suffix.lstrip('.') in (*FORMATOS, 'json') and archivo.stat().st_mtime < corte:
                    archivo.unlink()
            except OSError:
                pass
