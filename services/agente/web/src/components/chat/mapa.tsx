import { useMemo } from 'react'
import { CircleMarker, MapContainer, Polyline, TileLayer, Tooltip } from 'react-leaflet'
import 'leaflet/dist/leaflet.css'

import type { BloqueMapa } from '@/lib/api'

// Mismas teselas que el tablero (Esri: sin clave de API ni cabecera Referer).
const TESELAS = 'https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer/tile/{z}/{y}/{x}'
const ATRIBUCION = 'Tiles &copy; Esri &mdash; Source: Esri, DeLorme, NAVTEQ, USGS, OpenStreetMap contributors'
const CENTRO: [number, number] = [-1.2417, -78.6197]
const COLORES = ['#e0541a', '#3b5079', '#1baf7a', '#d4a845', '#7b6b8a']
const numero = new Intl.NumberFormat('es-EC', { maximumFractionDigits: 2 })

function valor(v: number, unidad?: string) {
  if (unidad === 'USD') return `$${numero.format(v)}`
  return unidad ? `${numero.format(v)} ${unidad}` : numero.format(v)
}

/** Mapa que dibuja el asistente: puntos (tamaño = valor) o el trazo GPS de un vehículo. */
export default function MapaChat({ m }: { m: BloqueMapa }) {
  const { limites, maximo } = useMemo(() => {
    const coords: [number, number][] = [
      ...m.puntos.map((p) => [p.lat, p.lon] as [number, number]),
      ...m.lineas.flatMap((l) => l.puntos),
    ]
    return {
      limites: coords.length > 1 ? coords : null,
      maximo: Math.max(...m.puntos.map((p) => p.valor), 1),
    }
  }, [m])
  const centro = limites?.[0] ?? (m.puntos[0] ? [m.puntos[0].lat, m.puntos[0].lon] as [number, number] : CENTRO)

  return (
    <figure className="overflow-hidden rounded-md border bg-card">
      <figcaption className="px-3 pt-3 pb-2">
        <div className="font-heading text-sm font-semibold">{m.titulo}</div>
        {m.detalle && <div className="text-xs text-muted-foreground">{m.detalle}</div>}
      </figcaption>
      <MapContainer center={centro} zoom={13} scrollWheelZoom={false} className="h-80 w-full"
                    bounds={limites ?? undefined} boundsOptions={{ padding: [24, 24] }} aria-label={m.titulo}>
        <TileLayer url={TESELAS} attribution={ATRIBUCION} maxZoom={18} />
        {m.lineas.map((l, i) => (
          <Polyline key={l.ruta + i} positions={l.puntos}
                    pathOptions={{ color: COLORES[i % COLORES.length], weight: 4, opacity: 0.85 }}>
            <Tooltip sticky><span className="font-mono text-xs">Ruta {l.ruta}</span></Tooltip>
          </Polyline>
        ))}
        {m.lineas.map((l, i) => l.puntos.length > 0 && (
          <CircleMarker key={`inicio-${i}`} center={l.puntos[0]} radius={6}
                        pathOptions={{ color: '#fff', weight: 2, fillColor: COLORES[i % COLORES.length], fillOpacity: 1 }}>
            <Tooltip>Inicio · ruta {l.ruta}</Tooltip>
          </CircleMarker>
        ))}
        {m.puntos.map((p, i) => (
          <CircleMarker key={`${p.lat},${p.lon},${i}`} center={[p.lat, p.lon]}
                        radius={4 + 16 * Math.sqrt(Math.max(p.valor, 0) / maximo)}
                        pathOptions={{ color: '#fff', weight: 1, fillColor: '#e0541a', fillOpacity: 0.6 }}>
            <Tooltip>
              <span className="font-mono text-xs">{p.etiqueta} · {valor(p.valor, m.unidad)}</span>
            </Tooltip>
          </CircleMarker>
        ))}
      </MapContainer>
      {m.lineas.length > 1 && (
        <ul className="flex flex-wrap gap-x-4 gap-y-1 px-3 py-2 text-xs text-muted-foreground">
          {m.lineas.map((l, i) => (
            <li key={l.ruta + i} className="flex items-center gap-1.5">
              <span className="h-1 w-4 rounded" style={{ background: COLORES[i % COLORES.length] }} /> Ruta {l.ruta}
            </li>
          ))}
        </ul>
      )}
    </figure>
  )
}
