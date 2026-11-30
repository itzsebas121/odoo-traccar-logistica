# Seed histórica de 6 meses y limpieza del ETL

`seeds/seed_historico.py` carga en Odoo y Traccar un historial de 6 meses construido a partir de los datos reales.
También mete a propósito datos erróneos, para comprobar que el ETL los detecta y los limpia antes de que lleguen al
Data Warehouse, a los tableros y al modelo de demanda.

## Qué toma de los datos reales

El script no inventa el negocio: lee de Odoo lo que ya existe y simula pedidos encima.

| Dato real (Odoo) | Para qué se usa |
|---|---|
| Catálogo activo (49 productos, 7 categorías, precios e IVA) | Productos de cada pedido. Los perfiles de compra (`seeds/data/historico.json`) son los del mercado original y se quedan solo con los códigos que siguen en el catálogo. Los productos que ya se vendieron de verdad pesan más |
| Zonas (`logistica.zona`, con su centro) | Los clientes simulados se reparten alrededor del centro de cada zona, según su peso |
| Bodega y radio de cobertura | Todos los clientes quedan dentro de la cobertura; las rutas salen de la bodega y vuelven a ella |
| Vehículos con conductor y su GPS | Una ruta diaria por vehículo, y el GPS de esa ruta va a su equipo de Traccar |
| GPS real ya registrado | Los días en que un vehículo ya tiene posiciones reales no se le envía GPS simulado, para no mezclar recorridos |

## Qué crea

| | Cantidad aproximada |
|---|---|
| Clientes simulados (`CLH-*`) | 224 (hogares, restaurantes, cafeterías, instituciones, oficinas), con clientes que se pierden y otros nuevos a mitad del periodo |
| Pedidos (`PED-*`), facturados y cobrados | ~4 000 en 157 días hábiles (unos 25 al día), con más compras en quincena y fin de mes y un crecimiento suave |
| Rutas de despacho cerradas | ~590, con paradas, entregas fallidas y reprogramaciones |
| Posiciones GPS en Traccar | ~57 000 (una por minuto en cada ruta) |

En el ETL todo esto cuenta como dato **REAL**: no usa los prefijos `H-`/`HOY-` del demo. Así lo usan el modelo de
demanda y los tableros. Los registros quedan marcados (`origin = seed-historico` en los pedidos y
`optimization_version = seed-historico-1` en las rutas) para poder identificarlos y borrarlos.

## Datos erróneos y regla del ETL que los atrapa

Todos van marcados (pedidos `ERR-*`, clientes `CLHERR-*`, productos con `description_sale = seed-error`). El detalle
queda en el parámetro de Odoo `logistica_demo.errores_inyectados`.

| Error inyectado | Cant. | Qué hace el ETL |
|---|---|---|
| Línea con cantidad 0 | 5 | `venta: importe_invalido` (rechazada) |
| Línea con cantidad negativa | 5 | `venta: importe_invalido` |
| Línea con precio negativo | 5 | `venta: importe_invalido` |
| Subtotal y total que no cuadran con cantidad × precio | 6 | `venta: importe_inconsistente` |
| Pedido con fecha futura | 5 | `venta: fechas_incoherentes` (todas sus líneas) |
| Coordenadas imposibles en el pedido y en su entrega (lat 200, lon −500…) | 6 | `venta` y `entrega: coordenadas_invalidas` |
| Pedido enviado dos veces (mismo cliente y líneas, 40 s después) | 8 | `venta: duplicado`: se queda el primero |
| Entrega sin destinatario | 5 | Corregida: toma el cliente de su pedido (`cliente_desde_pedido`) |
| Entrega entregada de un pedido anulado | 5 | `entrega: relacion_huerfana` |
| Entrega con un estado que no existe (`extraviado`) | 4 | `entrega: estado_invalido` |
| Ruta que termina antes de empezar | 3 | `ruta: fechas_incoherentes`, y sus paradas `parada: relacion_huerfana` |
| Ruta con km planificados negativos | 3 | `ruta: distancia_negativa`, y sus paradas `parada: relacion_huerfana` |
| Cliente dado de alta dos veces (mismo punto, nombre con mayúsculas y espacios distintos) | 8 | `cliente: duplicado`; sus ventas se cargan con el cliente original (`duplicado_reasignado`) |
| Cliente sin nombre | 4 | Corregido: «Cliente sin nombre #id» (`nombre_vacio`) |
| Nombres y ciudades mal escritos (`"  carlos   PEREZ "`, `" AMBATO "`) | 6 | Corregido: `Carlos Perez`, `Ambato` (`texto_normalizado`) |
| Producto dado de alta dos veces (mismo código) | 4 | `producto: duplicado`; sus ventas van al producto original |
| GPS de un equipo que no está en ningún vehículo | 120 pos. | `posicion: dispositivo_sin_vehiculo` (y sus viajes) |
| GPS a 260-340 km/h | 15 pos. | `posicion: velocidad_anomala` (y el viaje: `recorrido: velocidad_anomala`) |
| Salto de 40-60 km en 30 s | 15 pos. | `posicion: salto_gps` |
| Posición en (0, 0) (GPS sin señal) | 10 pos. | `posicion: coordenadas_invalidas` |

Lo rechazado no llega al DWH: queda en la tabla `rechazados` de staging con su motivo y el registro original. Lo
corregido sí se carga, ya limpio. El resultado se ve en:

- `docker compose --profile etl run --rm etl report`: rechazos sin resolver por entidad y motivo.
- La vista `v_bi_etl_rechazos_motivo`: por corrida, entidad y motivo, separando `rechazado` de `corregido`. También
  `v_bi_etl_calidad` (columna nueva `corregidos`).
- BI (Streamlit) → pestaña *Calidad del ETL* → «Limpieza de la ultima corrida».

Lo que la base de Odoo no permite **no** se simula, porque no puede existir: una línea de venta sin producto (lo impide
una restricción CHECK de Odoo), un pedido sin cliente o una parada sin entrega (columnas NOT NULL).

## Ejecutar en Dokploy (servidor)

**Opción A, sin terminal.** En *Environment* agregue `SEED_HISTORICO=true` y pulse **Redeploy**. El servicio `seed`
ejecuta `seed.py` y después `seed_historico.py`, que tarda unos 20-30 minutos la primera vez. Es idempotente: en los
siguientes despliegues no repite nada, así que puede dejar la variable o quitarla. El progreso aparece en los
registros del servicio `seed`.

**Opción B, desde la terminal del host** (SSH, en la carpeta del proyecto que creó Dokploy):

```bash
docker compose -p <proyecto> --profile historico run --rm seed-historico --plan   # qué haría, sin escribir
docker compose -p <proyecto> --profile historico run --rm seed-historico          # carga
```

**Después**, una corrida completa del ETL. El `etl-scheduler` la hace solo en su siguiente horario (03:00 o 12:00),
porque detecta que cambió el historial. Para no esperar:

```bash
docker compose -p <proyecto> --profile etl run --rm etl run --mode full
docker compose -p <proyecto> --profile etl run --rm etl report
```

La primera corrida tarda unos 20-25 minutos: Traccar calcula los viajes de 6 meses. Después, `ml-programado` ve la
corrida nueva y recalcula el pronóstico solo, y los tableros de Odoo y del asistente muestran los datos.

Opciones del script: `--meses N`, `--sin-errores`, `--sin-gps`, `--dias-por-lote N` (días por llamada a Odoo, 2 por
defecto), `--recalcular-odometro` y `--reiniciar` (borra el historial y los errores).

## Ejecutar en local con una copia del servidor

```bash
./scripts/restaurar_backup.sh backups/odoo_<db>_<fecha>.zip backups/traccar_<fecha>.dump
docker compose --profile historico run --rm seed-historico
docker compose --profile etl run --rm etl run --mode full
```

Como la seed es determinista y parte de los mismos datos, local y servidor generan el mismo historial. Por eso el
modelo de demanda se entrena en local con estos datos y solo se sube el resultado (`services/ml/models`).

## Dos ajustes de Traccar y del ETL que hacían falta

- **`report.fastThreshold` en `traccar/entrypoint.sh`.** Para ventanas de más de un día, Traccar calculaba los
  viajes con sus eventos `deviceMoving`/`deviceStopped`. Esos eventos no existen para posiciones que llegan con fecha
  anterior a la última del equipo (el historial, o un teléfono que sube tarde lo que guardó sin cobertura), así que
  esos viajes no aparecían. Ahora se calculan siempre desde las posiciones.
- **El odómetro de Traccar.** Por el mismo motivo, Traccar medía cada posición histórica contra la última real del
  equipo. La seed recalcula `distance` y `totalDistance` en orden de fecha (`--recalcular-odometro`).
- **Viajes por tramos en el ETL.** Traccar tarda unos 0,25 s por viaje: un mes de un vehículo con reparto diario pasa
  de 30 s. Las ventanas de más de 7 días se piden en tramos de 7 días cortados a medianoche local, con espera de 120 s
  (`ETL_TRACCAR_TIMEOUT_S`).
