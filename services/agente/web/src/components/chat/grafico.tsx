import { useMemo } from 'react'
import { Area, AreaChart, Bar, BarChart, CartesianGrid, Cell, Line, LineChart, Pie, PieChart, XAxis, YAxis } from 'recharts'

import {
  ChartContainer, ChartLegend, ChartLegendContent, ChartTooltip, ChartTooltipContent, type ChartConfig,
} from '@/components/ui/chart'
import type { BloqueGrafico } from '@/lib/api'

const COLORES = ['var(--chart-1)', 'var(--chart-2)', 'var(--chart-3)', 'var(--chart-4)', 'var(--chart-5)', 'var(--muted-foreground)']
const numero = new Intl.NumberFormat('es-EC', { maximumFractionDigits: 2 })
const compacto = new Intl.NumberFormat('es-EC', { notation: 'compact', maximumFractionDigits: 1 })

function conUnidad(v: number, unidad?: string | null, corto = false) {
  const n = corto ? compacto.format(v) : numero.format(v)
  if (!unidad) return n
  if (unidad === 'USD' || unidad === '$') return `$${n}`
  if (unidad === '%') return `${n} %`
  return `${n} ${unidad}`
}

function FilaTooltip({ nombre, valor, color }: { nombre: string; valor: string; color: string }) {
  return (
    <div className="flex w-full items-center gap-2">
      <span className="size-2.5 shrink-0 rounded-[2px]" style={{ background: color }} />
      <span className="flex-1 text-muted-foreground">{nombre}</span>
      <span className="font-mono font-medium tabular-nums">{valor}</span>
    </div>
  )
}

/** Gráfico que el asistente dibuja en el chat con datos de sus consultas. */
export default function GraficoChat({ g }: { g: BloqueGrafico }) {
  // Recharts usa claves simples; los nombres de serie pueden tener espacios o tildes.
  const claves = g.series.map((_, i) => `s${i}`)
  const config = useMemo<ChartConfig>(() => Object.fromEntries(
    g.series.map((s, i) => [`s${i}`, { label: s.nombre, color: COLORES[i % COLORES.length] }])), [g.series])
  const datos = useMemo(() => g.etiquetas.map((etiqueta, j) => ({
    etiqueta, ...Object.fromEntries(g.series.map((s, i) => [`s${i}`, s.valores[j]])),
  })), [g])
  const formato = (v: unknown) => conUnidad(Number(v), g.unidad)
  const ejes = (
    <>
      <CartesianGrid vertical={false} />
      <XAxis dataKey="etiqueta" tickLine={false} axisLine={false} tickMargin={8} minTickGap={16}
             tickFormatter={(v: string) => (v.length > 14 ? `${v.slice(0, 13)}…` : v)} />
      <YAxis tickLine={false} axisLine={false} width={56} tickFormatter={(v) => conUnidad(Number(v), g.unidad, true)} />
      <ChartTooltip content={<ChartTooltipContent formatter={(v, n) => (
        <FilaTooltip nombre={String(config[String(n)]?.label ?? n)} valor={formato(v)} color={`var(--color-${n})`} />)} />} />
      {claves.length > 1 && <ChartLegend content={<ChartLegendContent />} />}
    </>
  )

  return (
    <figure className="rounded-md border bg-card p-3">
      <figcaption className="mb-2 font-heading text-sm font-semibold">{g.titulo}</figcaption>
      <ChartContainer config={config} className="aspect-auto h-64 w-full">
        {g.vista === 'torta' ? (
          <PieChart>
            <ChartTooltip content={<ChartTooltipContent hideLabel formatter={(v, n, item) => (
              <FilaTooltip nombre={String(n)} valor={formato(v)} color={String(item.payload?.fill ?? '')} />)} />} />
            <Pie data={datos} dataKey="s0" nameKey="etiqueta" innerRadius="45%" outerRadius="80%" stroke="var(--card)" strokeWidth={2}>
              {datos.map((d, i) => <Cell key={d.etiqueta} fill={COLORES[i % COLORES.length]} />)}
            </Pie>
          </PieChart>
        ) : g.vista === 'barras' ? (
          <BarChart data={datos} margin={{ left: 4, right: 8 }}>
            {ejes}
            {claves.map((k) => <Bar key={k} dataKey={k} fill={`var(--color-${k})`} radius={[3, 3, 0, 0]} maxBarSize={36} />)}
          </BarChart>
        ) : g.vista === 'area' ? (
          <AreaChart data={datos} margin={{ left: 4, right: 8 }}>
            {ejes}
            {claves.map((k) => (
              <Area key={k} dataKey={k} type="monotone" fill={`var(--color-${k})`} fillOpacity={0.2}
                    stroke={`var(--color-${k})`} strokeWidth={2} connectNulls />
            ))}
          </AreaChart>
        ) : (
          <LineChart data={datos} margin={{ left: 4, right: 8 }}>
            {ejes}
            {claves.map((k) => (
              <Line key={k} dataKey={k} type="monotone" stroke={`var(--color-${k})`} strokeWidth={2}
                    dot={datos.length <= 31 ? { r: 2.5 } : false} connectNulls />
            ))}
          </LineChart>
        )}
      </ChartContainer>
      {g.vista === 'torta' && (
        <ul className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground">
          {datos.map((d, i) => (
            <li key={d.etiqueta} className="flex items-center gap-1.5">
              <span className="size-2 rounded-[2px]" style={{ background: COLORES[i % COLORES.length] }} />
              {d.etiqueta}
            </li>
          ))}
        </ul>
      )}
    </figure>
  )
}
