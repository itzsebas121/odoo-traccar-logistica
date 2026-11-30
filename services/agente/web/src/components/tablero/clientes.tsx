import { Bar, BarChart, CartesianGrid, XAxis, YAxis } from 'recharts'

import { Badge } from '@/components/ui/badge'
import {
  ChartContainer, ChartLegend, ChartLegendContent, ChartTooltip, ChartTooltipContent, type ChartConfig,
} from '@/components/ui/chart'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import type { ClientesTablero } from '@/lib/api'

import { Kpi, Panel, SinDatos, VerDatos } from './comun'
import { fmt } from './datos'
import { Fila } from './resumen'

const SEMANAS: ChartConfig = {
  activos: { label: 'Compraron', color: 'var(--serie-1)' },
  nuevos: { label: 'Primera compra', color: 'var(--serie-2)' },
}

export function Clientes({ datos }: { datos: ClientesTablero }) {
  const k = datos.kpi

  return (
    <div className="grid gap-4">
      <div className="grid grid-cols-2 gap-3 sm:gap-4 xl:grid-cols-4">
        <Kpi titulo="Clientes que compraron" valor={fmt.entero(k.activos)} variacion={k.variacion_activos}
             contra="que el periodo anterior" />
        <Kpi titulo="Clientes nuevos" valor={fmt.entero(k.nuevos)} detalle="Hicieron su primera compra en el periodo" />
        <Kpi titulo="Recurrentes" valor={fmt.pct(k.pct_recurrentes)}
             detalle={`${fmt.entero(k.recurrentes)} compraron más de una vez`} />
        <Kpi titulo="Venta por cliente" valor={fmt.dineroExacto(k.importe_por_cliente)}
             detalle={k.inactivos ? `${fmt.entero(k.inactivos)} dejaron de comprar` : undefined} />
      </div>

      <Panel titulo="Clientes por semana" descripcion="Cuántos clientes distintos compraron cada semana y cuántos lo hicieron por primera vez.">
        {datos.semanas.length === 0 ? <SinDatos>Sin compras en el periodo.</SinDatos> : (
          <>
            <ChartContainer config={SEMANAS} className="aspect-auto h-64 w-full">
              <BarChart data={datos.semanas} margin={{ left: 0, right: 8 }} barGap={2}>
                <CartesianGrid vertical={false} />
                <XAxis dataKey="semana" tickLine={false} axisLine={false} tickMargin={8} minTickGap={24}
                       tickFormatter={(v) => `sem. ${fmt.dia(String(v))}`} />
                <YAxis tickLine={false} axisLine={false} width={36} allowDecimals={false} />
                <ChartTooltip cursor={false} content={<ChartTooltipContent labelFormatter={(v) => `Semana del ${fmt.dia(String(v))}`}
                  formatter={(v, n) => <Fila nombre={SEMANAS[String(n)]?.label} valor={fmt.entero(Number(v))} color={`var(--color-${n})`} />} />} />
                <ChartLegend content={<ChartLegendContent />} />
                <Bar dataKey="activos" fill="var(--color-activos)" radius={[4, 4, 0, 0]} maxBarSize={28} />
                <Bar dataKey="nuevos" fill="var(--color-nuevos)" radius={[4, 4, 0, 0]} maxBarSize={28} />
              </BarChart>
            </ChartContainer>
            <VerDatos filas={datos.semanas} columnas={[
              { clave: 'semana', titulo: 'Semana del', formato: (v: string) => fmt.diaAnio(v) },
              { clave: 'activos', titulo: 'Compraron', formato: (v: number) => fmt.entero(v) },
              { clave: 'nuevos', titulo: 'Primera compra', formato: (v: number) => fmt.entero(v) },
            ]} />
          </>
        )}
      </Panel>

      <div className="grid gap-4 xl:grid-cols-2">
        <Panel titulo="Mejores clientes" descripcion="Los que más compraron en el periodo.">
          {datos.top.length === 0 ? <SinDatos>Sin compras en el periodo.</SinDatos> : (
            <div className="max-h-96 overflow-auto">
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Cliente</TableHead>
                    <TableHead className="text-right">Pedidos</TableHead>
                    <TableHead className="text-right">Ventas</TableHead>
                    <TableHead className="text-right">Última compra</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {datos.top.map((c) => (
                    <TableRow key={c.cliente}>
                      <TableCell className="max-w-56">
                        <span className="block truncate font-medium" title={c.cliente}>{c.cliente}</span>
                        <span className="flex items-center gap-1.5 text-xs text-muted-foreground">
                          {c.zona ?? 'Sin zona'}
                          {c.nuevo && <Badge variant="outline" className="h-4 px-1.5 text-[10px]">nuevo</Badge>}
                        </span>
                      </TableCell>
                      <TableCell className="text-right tabular-nums">{fmt.entero(c.pedidos)}</TableCell>
                      <TableCell className="text-right tabular-nums">{fmt.dineroExacto(c.importe)}</TableCell>
                      <TableCell className="text-right tabular-nums">{fmt.dia(c.ultima_compra)}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </div>
          )}
        </Panel>

        <Panel titulo="Dejaron de comprar"
               descripcion={`Compraron en los ${datos.dias_inactivo} días anteriores al periodo, pero no en el periodo. Ordenados por lo que compraban.`}>
          {datos.inactivos.length === 0 ? <SinDatos>Ningún cliente habitual dejó de comprar.</SinDatos> : (
            <div className="max-h-96 overflow-auto">
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Cliente</TableHead>
                    <TableHead className="text-right">Compraba</TableHead>
                    <TableHead className="text-right">Última compra</TableHead>
                    <TableHead className="text-right">Días sin comprar</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {datos.inactivos.map((c) => (
                    <TableRow key={c.cliente}>
                      <TableCell className="max-w-56">
                        <span className="block truncate font-medium" title={c.cliente}>{c.cliente}</span>
                        <span className="text-xs text-muted-foreground">{c.zona ?? 'Sin zona'}</span>
                      </TableCell>
                      <TableCell className="text-right tabular-nums">
                        {fmt.dineroExacto(c.importe)}
                        <span className="block text-xs text-muted-foreground">{fmt.entero(c.pedidos)} pedidos</span>
                      </TableCell>
                      <TableCell className="text-right tabular-nums">{fmt.dia(c.ultima_compra)}</TableCell>
                      <TableCell className="text-right tabular-nums">{fmt.entero(c.dias_sin_comprar)}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </div>
          )}
        </Panel>
      </div>
    </div>
  )
}
