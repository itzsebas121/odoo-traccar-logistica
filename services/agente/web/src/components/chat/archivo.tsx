import { DownloadSimpleIcon, FileCsvIcon, FilePdfIcon, FileXlsIcon } from '@phosphor-icons/react'

import { Button } from '@/components/ui/button'
import type { BloqueArchivo } from '@/lib/api'

function tamano(bytes: number) {
  return bytes < 1024 * 1024 ? `${Math.max(1, Math.round(bytes / 1024))} KB` : `${(bytes / 1024 / 1024).toFixed(1)} MB`
}

function detalle(a: BloqueArchivo) {
  if (a.formato === 'pdf') return `PDF · ${a.paginas} ${a.paginas === 1 ? 'página' : 'páginas'}`
  const filas = `${a.filas ?? 0} ${a.filas === 1 ? 'fila' : 'filas'}`
  if (a.formato === 'csv') return `CSV · ${filas}`
  return `Excel · ${a.hojas} ${a.hojas === 1 ? 'hoja' : 'hojas'} · ${filas}`
}

/** Archivo generado por el asistente (reporte PDF, Excel o CSV), con su botón de descarga. */
export function ArchivoChat({ a }: { a: BloqueArchivo }) {
  const Icono = a.formato === 'xlsx' ? FileXlsIcon : a.formato === 'csv' ? FileCsvIcon : FilePdfIcon
  return (
    <div className="flex items-center gap-3 rounded-md border bg-card px-3 py-3">
      <span className="flex size-10 shrink-0 items-center justify-center rounded bg-senal-suave text-senal">
        <Icono size={22} weight="duotone" />
      </span>
      <div className="min-w-0 flex-1">
        <div className="truncate font-medium">{a.titulo}</div>
        <div className="font-mono text-[11px] text-muted-foreground">
          {detalle(a)} · {tamano(a.bytes)}
        </div>
      </div>
      <Button asChild size="sm">
        <a href={a.url} download={a.nombre}>
          <DownloadSimpleIcon size={16} weight="bold" /> Descargar
        </a>
      </Button>
    </div>
  )
}
