# -*- coding: utf-8 -*-
import json
import unittest
from datetime import date

from seeds import seed_historico as h

ZONAS = [{'code': 'centro', 'name': 'Centro', 'lat': -1.2417, 'lon': -78.6197},
         {'code': 'huachi', 'name': 'Huachi', 'lat': -1.27, 'lon': -78.628},
         {'code': 'otra', 'name': 'Otra', 'lat': -1.28, 'lon': -78.59}]
BODEGA = (-1.2677, -78.6242)


def _config():
    with open(h.CONFIG, encoding='utf-8') as archivo:
        return json.load(archivo)


class SeedHistoricoTest(unittest.TestCase):

    def test_clientes_deterministas_y_dentro_de_cobertura(self):
        config = _config()['clientes']
        a = h.generar_clientes(config, ZONAS, BODEGA, 19.5, 2026)
        b = h.generar_clientes(config, ZONAS, BODEGA, 19.5, 2026)
        self.assertEqual(a, b)
        self.assertEqual(len(a), sum(g['cantidad'] for g in config['grupos']))
        self.assertEqual(len({c['ref'] for c in a}), len(a))
        self.assertEqual(len({c['name'] for c in a}), len(a))
        for c in a:
            self.assertLessEqual(h.km((c['latitud'], c['longitud']), BODEGA), 19.5)
            self.assertIn(c['zona'], {'centro', 'huachi', 'otra'})
            self.assertTrue(c['ref'].startswith('CLH-'))

    def test_periodo_termina_ayer(self):
        desde, hasta = h.fechas(6, date(2026, 11, 29))
        self.assertEqual(hasta, date(2026, 11, 28))
        self.assertEqual(desde, date(2026, 5, 30))

    def test_segmentos_con_fechas(self):
        seg = h.segmentos_con_fechas({'nuevo': {'probabilidad': 0.9, 'desde_mes': 4},
                                      'perdido': {'probabilidad': 0.9, 'hasta_mes': 3}, '_comentario': 'x'},
                                     date(2026, 5, 30), 6)
        self.assertEqual(set(seg), {'nuevo', 'perdido'})
        self.assertEqual(seg['nuevo']['desde'], '2026-08-29')
        self.assertEqual(seg['perdido']['hasta'], '2026-08-29')
        self.assertNotIn('desde_mes', seg['nuevo'])

    def test_perfiles_solo_con_productos_del_catalogo(self):
        perfiles = {'hogar': {'lineas': [1, 2], 'cantidad': [1, 1], 'productos': {'A': 1, 'B': 2},
                              'extras': {'probabilidad': 0.1, 'cantidad': [1, 1], 'productos': {'X': 1}}},
                    'vacio': {'lineas': [1, 1], 'cantidad': [1, 1], 'productos': {'Z': 1}}}
        salida = h.perfiles_validos(perfiles, {'A', 'B'}, vendidos={'A'})
        self.assertEqual(set(salida), {'hogar'})
        self.assertEqual(salida['hogar']['productos'], {'A': 4, 'B': 2})   # lo vendido de verdad pesa mas
        self.assertNotIn('extras', salida['hogar'])

    def test_volumen_esperado_cerca_de_25_por_dia(self):
        config = _config()
        clientes = h.generar_clientes(config['clientes'], ZONAS, BODEGA, 19.5, 2026)
        segmentos = h.segmentos_con_fechas(config['segmentos'], date(2026, 5, 30), 6)
        por_dia = h.pedidos_esperados(clientes, segmentos, 157) / 157
        self.assertGreater(por_dia, 18)
        self.assertLess(por_dia, 35)

    def test_errores_de_gps(self):
        dia = date(2026, 8, 3)
        salto = h.puntos_error('salto_gps', BODEGA, dia, 9, 1)
        self.assertTrue(any(h.km((p['lat'], p['lon']), BODEGA) > 30 for p in salto))
        rapidos = h.puntos_error('velocidad_anomala', BODEGA, dia, 5, 1)
        self.assertTrue(all(p['speed'] / h.KNOTS_POR_KMH > 150 for p in rapidos))
        ceros = h.puntos_error('coordenadas_cero', BODEGA, dia, 3, 1)
        self.assertTrue(all(p['lat'] == 0 and p['lon'] == 0 for p in ceros))
        marcas = [p['timestamp'] for p in h.puntos_error('dispositivo_huerfano', BODEGA, dia, 20, 1)]
        self.assertEqual(marcas, sorted(marcas))

    def test_cada_error_dice_que_regla_lo_detecta(self):
        errores = _config()['errores']
        for tipo, detalle in list(errores['tipos'].items()) + list(errores['gps'].items()):
            self.assertGreater(detalle['cantidad'], 0, tipo)
            self.assertTrue(detalle['esperado'], tipo)


if __name__ == '__main__':
    unittest.main()
