import { useCallback, useEffect, useMemo, useState } from 'react'
import { ArrowClockwiseIcon, CircleNotchIcon } from '@phosphor-icons/react'
import { toast } from 'sonner'

import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { api, ErrorApi, type Actividad as DatosActividad, type EventoAuditoria } from '@/lib/api'
import { cn } from '@/lib/utils'

const NOMBRES: Record<string, string> = {
  login: 'Inicio de sesión',
  login_fallido: 'Clave incorrecta',
  login_denegado: 'Acceso denegado',
  pregunta: 'Pregunta',
  respuesta: 'Respuesta',
  archivo_generado: 'Archivo generado',
  descarga: 'Descarga',
  bd_respaldo: 'Respaldo de base',
  bd_borrado: 'Respaldo borrado',
  bd_restaurar: 'Restauración de base',
}

const FILTROS = [
  { id: '', etiqueta: 'Todo' },
  { id: 'pregunta', etiqueta: 'Preguntas' },
  { id: 'archivo_generado', etiqueta: 'Archivos' },
  { id: 'login_fallido', etiqueta: 'Accesos fallidos' },
]

const numero = (n: number) => n.toLocaleString('es-EC')

function fecha(segundos: number) {
  return new Date(segundos * 1000).toLocaleString('es-EC', { day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit' })
}

function detalle(e: EventoAuditoria) {
  const d = e.detalle ?? {}
  switch (e.evento) {
    case 'pregunta':
      return String(d.texto ?? '')
    case 'respuesta': {
      const h = Array.isArray(d.herramientas) ? d.herramientas : []
      return `${d.resultado ?? ''}${h.length ? ` · ${h.join(', ')}` : ''}`
    }
    case 'archivo_generado':
      return `${String(d.formato ?? '').toUpperCase()} · ${d.titulo ?? ''}`
    case 'descarga':
      return String(d.nombre ?? d.id ?? '')
    default:
      return Object.entries(d).filter(([k]) => k !== 'conversacion').map(([k, v]) => `${k}: ${String(v)}`).join(' · ')
  }
}

function Etiqueta({ children }: { children: React.ReactNode }) {
  return <p className="font-mono text-[11px] uppercase tracking-[0.16em] text-muted-foreground">{children}</p>
}

export function Actividad({ alSesionCaducada }: { alSesionCaducada: () => void }) {
  const [datos, setDatos] = useState<DatosActividad | null>(null)
  const [filtro, setFiltro] = useState('')
  const [cargando, setCargando] = useState(false)

  const manejarError = useCallback((err: unknown) => {
    if (err instanceof ErrorApi && err.estado === 401) return alSesionCaducada()
    toast.error(err instanceof Error ? err.message : 'Error inesperado')
  }, [alSesionCaducada])

  const cargar = useCallback(() => {
    setCargando(true)
    api.actividad(filtro || undefined)
      .then(setDatos)
      .catch(manejarError)
      .finally(() => setCargando(false))
  }, [filtro, manejarError])

  useEffect(cargar, [cargar])


  // Uso de hoy y de los últimos 30 días por usuario.
  const resumenUso = useMemo(() => {
    const hoy = new Date().toLocaleDateString('en-CA')
    const porUsuario = new Map<string, { hoy: number; mes: number; turnos: number }>()
    for (const u of datos?.uso ?? []) {
      const r = porUsuario.get(u.login) ?? { hoy: 0, mes: 0, turnos: 0 }
      r.mes += u.tokens
      r.turnos += u.turnos
      if (u.dia === hoy) r.hoy += u.tokens
      porUsuario.set(u.login, r)
    }
    return [...porUsuario.entries()].sort((a, b) => b[1].mes - a[1].mes)
  }, [datos])

  return (
    <div className="fondo-plano h-full overflow-y-auto">
      <div className="mx-auto max-w-5xl space-y-8 px-4 py-8 md:px-8">
        <header className="flex flex-wrap items-end justify-between gap-4">
          <div>
            <p className="font-mono text-[11px] uppercase tracking-[0.2em] text-senal">Bitácora · Control</p>
            <h1 className="mt-2 font-heading text-2xl font-semibold tracking-tight md:text-3xl">Actividad del asistente</h1>
            <p className="mt-1 text-sm text-muted-foreground">Quién entró, qué preguntó, qué archivos se generaron y cuánto se consumió.</p>
          </div>
          <Button variant="outline" size="sm" onClick={cargar} disabled={cargando} className="gap-2">
            {cargando ? <CircleNotchIcon className="animate-spin" /> : <ArrowClockwiseIcon />} Actualizar
          </Button>
        </header>

        <section className="space-y-3">
          <Etiqueta>Consumo por usuario (tokens)</Etiqueta>
          <div className="overflow-x-auto rounded-lg border bg-card">
            <table className="cifras w-full text-sm">
              <thead className="border-b bg-muted/60 text-left font-mono text-[10.5px] uppercase tracking-[0.1em] text-muted-foreground">
                <tr><th className="px-4 py-2">Usuario</th><th className="px-4 py-2 text-right">Hoy</th><th className="px-4 py-2 text-right">30 días</th><th className="px-4 py-2 text-right">Respuestas</th></tr>
              </thead>
              <tbody>
                {resumenUso.length === 0 && (
                  <tr><td colSpan={4} className="px-4 py-6 text-center text-muted-foreground">Sin consumo registrado.</td></tr>
                )}
                {resumenUso.map(([login, r]) => {
                  const tope = datos?.tope_dia
                  const pct = tope ? Math.min(100, (r.hoy / tope) * 100) : 0
                  return (
                    <tr key={login} className="border-t border-dashed">
                      <td className="px-4 py-2 font-medium">{login}</td>
                      <td className="px-4 py-2 text-right">
                        {numero(r.hoy)}
                        {tope ? (
                          <div className="ml-auto mt-1 h-1 w-24 rounded bg-muted">
                            <div className={cn('h-1 rounded', pct > 85 ? 'bg-destructive' : 'bg-senal')} style={{ width: `${pct}%` }} />
                          </div>
                        ) : null}
                      </td>
                      <td className="px-4 py-2 text-right">{numero(r.mes)}</td>
                      <td className="px-4 py-2 text-right">{numero(r.turnos)}</td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
          {datos?.tope_dia ? <p className="text-xs text-muted-foreground">Tope diario por usuario: {numero(datos.tope_dia)} tokens (la entrada en caché cuenta un 10 %).</p> : null}
        </section>


        <section className="space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <Etiqueta>Registro de auditoría</Etiqueta>
            <div className="flex flex-wrap gap-1">
              {FILTROS.map((f) => (
                <button key={f.id} type="button" onClick={() => setFiltro(f.id)}
                  className={cn('rounded-full border px-3 py-1 text-xs transition-colors',
                    filtro === f.id ? 'border-senal bg-senal-suave' : 'hover:bg-muted')}>
                  {f.etiqueta}
                </button>
              ))}
            </div>
          </div>
          <div className="overflow-x-auto rounded-lg border bg-card">
            <table className="w-full text-sm">
              <tbody>
                {(datos?.eventos ?? []).length === 0 && (
                  <tr><td className="px-4 py-6 text-center text-muted-foreground">Sin eventos.</td></tr>
                )}
                {datos?.eventos.map((e, i) => (
                  <tr key={i} className="border-t border-dashed first:border-t-0 align-top">
                    <td className="whitespace-nowrap px-4 py-2 font-mono text-[11px] text-muted-foreground">{fecha(e.momento)}</td>
                    <td className="whitespace-nowrap px-2 py-2 text-xs font-medium">{e.login ?? '—'}</td>
                    <td className="whitespace-nowrap px-2 py-2">
                      <Badge variant={e.evento.includes('fallido') || e.evento.includes('denegado') ? 'destructive' : 'outline'} className="font-mono text-[10px]">
                        {NOMBRES[e.evento] ?? e.evento}
                      </Badge>
                    </td>
                    <td className="max-w-md px-4 py-2 text-xs text-muted-foreground"><span className="line-clamp-2">{detalle(e)}</span></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      </div>
    </div>
  )
}
