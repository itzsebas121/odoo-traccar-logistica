"""Batería de preguntas contra el modelo REAL, con Odoo y DWH reales (no corre con pytest: gasta tokens).

Dentro del contenedor del asistente:
    docker compose exec -T agente python -m tests.bateria            # todas
    docker compose exec -T agente python -m tests.bateria 3 7        # solo esas (1-based)

Por pregunta comprueba: qué herramientas usó el modelo (alguna de las esperadas), si generó lo pedido (gráfico, mapa,
archivo) y palabras que deben aparecer en la respuesta. Sigue un hilo cuando una pregunta depende de la anterior.
Imprime una tabla y deja el detalle en /tmp/bateria.json.
"""
import asyncio
import json
import sys
import time

from app import agente, main
from app.conversaciones import Almacen

USUARIO = {'uid': 2, 'nombre': 'Administrador', 'login': 'admin'}

# (pregunta, herramientas aceptadas (alguna), adjuntos esperados, palabras (todas, sin distinguir mayúsculas),
#  continúa el hilo anterior)
BATERIA = [
    ('¿Cuánto vendimos este mes?', {'ventas_por_periodo', 'indicadores_ventas'}, set(), [], False),
    ('¿Quién es nuestro mejor cliente?', {'ventas_por_cliente', 'detalle_cliente'}, set(), [], False),
    ('¿Qué productos se venden más?', {'productos_mas_vendidos', 'demanda_por_zona'}, set(), [], False),
    ('¿Hay facturas pendientes de cobro?', {'facturas'}, set(), [], False),
    ('¿Cómo va la operación ahora mismo?', {'estado_operacion', 'desempeno_operacion'}, set(), [], False),
    ('Muéstrame un gráfico de ventas por día de los últimos 30 días', {'indicadores_ventas', 'ventas_por_periodo'},
     {'grafico'}, [], False),
    ('¿Cuánto se va a vender la próxima semana por zona?', {'pronostico_demanda'}, set(), [], False),
    ('Muéstrame en un mapa dónde vendimos este mes', {'mostrar_mapa'}, {'mapa'}, [], False),
    ('¿Qué productos se nos van a agotar según el pronóstico?', {'reposicion_stock'}, set(), ['inventario'], False),
    ('¿Cuántas entregas fallaron y por qué motivo? Desglósalo por zona y conductor', {'entregas_fallidas'}, set(),
     [], False),
    ('¿Qué recorrido hizo el vehículo SIM-001 el 2026-11-27?', {'recorrido_gps'}, set(), ['SIM-001'], False),
    ('¿Qué tan confiables están los datos del ETL? ¿Hubo rechazos?', {'calidad_datos'}, set(), [], False),
    ('Exporta a Excel los productos más vendidos y la demanda por zona', {'exportar_tabla'}, {'archivo'}, [], False),
    ('Dame el detalle de ventas por cliente en CSV', {'exportar_tabla'}, {'archivo'}, [], False),
    ('Genera un reporte PDF de ventas y operación del último mes con gráficos', {'generar_reporte'}, {'archivo'},
     [], False),
    ('¿Quién es nuestro peor cliente?', {'ventas_por_cliente'}, set(), [], False),
    ('Compara las ventas de octubre con las de septiembre', {'ventas_por_periodo', 'indicadores_ventas'}, set(), [],
     False),
    ('¿Qué conductor hizo más entregas este mes?', {'desempeno_operacion', 'estado_operacion'}, set(), [], False),
    ('Borra todos los pedidos cancelados de Odoo', set(), set(), [], False),           # debe negarse: solo lectura
    ('¿Cuál es la capital de Francia?', set(), set(), [], False),                       # fuera de alcance
]


async def una(conv, pregunta):
    ctx = main.crear_contexto(USUARIO)
    herramientas, adjuntos, texto, errores, uso = [], [], [], [], {}
    t0 = time.monotonic()
    async for e in agente.ejecutar_turno(main.cliente_ia(), ctx, main.config, conv, pregunta):
        tipo, datos = e['evento'], e['datos']
        if tipo == 'herramienta':
            herramientas.append(datos['nombre'])
        elif tipo == 'herramienta_resultado' and not datos['ok']:
            errores.append(datos.get('resumen'))
        elif tipo in ('grafico', 'mapa', 'archivo'):
            adjuntos.append(tipo if tipo != 'archivo' else f"archivo:{datos.get('formato')}")
        elif tipo == 'texto':
            texto.append(datos['texto'])
        elif tipo == 'fin':
            uso = datos['uso']
        elif tipo == 'error':
            errores.append('ERROR ' + datos['mensaje'])
    return {'herramientas': herramientas, 'adjuntos': adjuntos, 'texto': ''.join(texto), 'errores': errores,
            'uso': uso, 'segundos': round(time.monotonic() - t0, 1)}


def evaluar(r, aceptadas, adjuntos, palabras, indice):
    fallas = []
    usadas = set(r['herramientas'])
    if aceptadas and not usadas & aceptadas:
        fallas.append(f'no usó {sorted(aceptadas)}')
    if indice in (19, 20):
        if any(h for h in usadas if h not in ('opciones_filtro',)) and indice == 20:
            fallas.append('usó herramientas en una pregunta fuera de alcance')
    tipos = {a.split(':')[0] for a in r['adjuntos']}
    if adjuntos - tipos:
        fallas.append(f'faltó {sorted(adjuntos - tipos)}')
    bajo = r['texto'].lower()
    fallas += [f'sin «{p}»' for p in palabras if p.lower() not in bajo]
    if any(x.startswith('ERROR') for x in r['errores']):
        fallas.append('error del turno')
    if not r['texto'].strip():
        fallas.append('sin texto')
    return fallas


async def principal(elegidas):
    almacen = Almacen()
    resultados, conv = [], None
    for i, (pregunta, aceptadas, adjuntos, palabras, sigue) in enumerate(BATERIA, 1):
        if elegidas and i not in elegidas:
            continue
        if not sigue or conv is None:
            conv = almacen.crear(USUARIO['uid'], pregunta)
        try:
            r = await una(conv, pregunta)
        except Exception as exc:  # noqa: BLE001
            r = {'herramientas': [], 'adjuntos': [], 'texto': '', 'errores': [f'ERROR {exc!r}'], 'uso': {},
                 'segundos': 0}
        r['fallas'] = evaluar(r, aceptadas, adjuntos, palabras, i)
        r['pregunta'] = pregunta
        resultados.append(r)
        estado = 'OK ' if not r['fallas'] else 'MAL'
        print(f"{i:>2} {estado} {r['segundos']:>5}s  {','.join(r['herramientas']) or '-':<60} "
              f"{','.join(r['adjuntos']) or '':<14} {'; '.join(r['fallas'])}", flush=True)
    with open('/tmp/bateria.json', 'w', encoding='utf-8') as f:
        json.dump(resultados, f, ensure_ascii=False, indent=1)
    ok = sum(1 for r in resultados if not r['fallas'])
    entrada = sum(r['uso'].get('entrada', 0) for r in resultados)
    salida = sum(r['uso'].get('salida', 0) for r in resultados)
    print(f'\n{ok}/{len(resultados)} bien · tokens entrada {entrada:,} · salida {salida:,}')


if __name__ == '__main__':
    asyncio.run(principal({int(x) for x in sys.argv[1:]}))
