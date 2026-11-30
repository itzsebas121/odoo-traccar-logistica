import json
import os
import pathlib
from datetime import datetime

import joblib
from typing import Optional

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field, field_validator, model_validator

from . import ZONAS, integridad
from .features import build_features


class PredictIn(BaseModel):
    vehicle_code: str
    reference_datetime: datetime
    origin_zone: str

    @field_validator("origin_zone")
    @classmethod
    def _zona(cls, v):
        if v not in ZONAS:
            raise ValueError(f"origin_zone invalida; use una de {ZONAS}")
        return v


class DemandaIn(BaseModel):
    """Producto (id de Odoo o producto_sk del DWH) y ubicacion (lat/lon o unidad_id ya conocida)."""
    producto_id: Optional[int] = None
    producto_sk: Optional[int] = None
    lat: Optional[float] = Field(None, ge=-90, le=90)
    lon: Optional[float] = Field(None, ge=-180, le=180)
    unidad_id: Optional[str] = None
    horizonte: int = Field(7, ge=1, le=7)

    @model_validator(mode="after")
    def _completo(self):
        if self.producto_id is None and self.producto_sk is None:
            raise ValueError("indique producto_id (Odoo) o producto_sk (DWH)")
        if self.unidad_id is None and (self.lat is None or self.lon is None):
            raise ValueError("indique lat y lon, o unidad_id")
        return self


class _Recargable:
    """Recarga un joblib cuando cambia su firma (mtime, tamano): un reentrenamiento se ve sin reiniciar.

    Con `verificar=True` (modelos que vienen en el repo) el archivo debe coincidir con su hash en SHA256SUMS antes de
    cargarlo; si no, lanza ModeloNoVerificado y lo sigue lanzando hasta que el archivo cambie."""

    def __init__(self, ruta, verificar=False):
        self.ruta, self.verificar, self.obj, self.firma, self.error = ruta, verificar, None, None, None

    def __call__(self):
        try:
            st = self.ruta.stat()
        except FileNotFoundError:
            return self.obj
        firma = (st.st_mtime_ns, st.st_size)
        if firma != self.firma:
            if self.verificar:
                try:
                    integridad.verificar(self.ruta)
                except integridad.ModeloNoVerificado as exc:
                    self.firma, self.error = firma, exc
                    raise
            self.obj = joblib.load(self.ruta)
            self.firma, self.error = firma, None
        if self.error is not None:
            raise self.error
        return self.obj


def create_app(model_dir=None, analisis_dir=None) -> FastAPI:
    mdir = pathlib.Path(model_dir or os.environ.get("MODEL_DIR", "models"))
    adir = pathlib.Path(analisis_dir or os.environ.get("ANALISIS_DIR", "analisis"))
    demanda = _Recargable(mdir / "demanda.joblib", verificar=True)
    # Pronostico hecho en este servidor con sus datos (mlsvc.demanda.predecir, sin entrenar): manda sobre el del paquete.
    # No va en SHA256SUMS: lo escribe el propio servidor al correr ml-predecir.
    prediccion = _Recargable(mdir / "demanda_prediccion.joblib")
    app = FastAPI(title="Prediccion de destinos")
    model_file = mdir / "model.joblib"
    state = {"model": None, "firma": None, "error": None}

    def cargar():
        # Recarga model.joblib cuando cambia su firma (mtime, tamano): un reentrenamiento
        # con el servicio ya arrancado se refleja en /predict sin reiniciar. Un stat por llamada.
        try:
            st = model_file.stat()
        except FileNotFoundError:
            return state["model"]
        firma = (st.st_mtime_ns, st.st_size)
        if firma != state["firma"]:
            try:
                integridad.verificar(model_file)
            except integridad.ModeloNoVerificado as exc:
                state.update(model=None, firma=firma, error=str(exc))
                return None
            state.update(model=joblib.load(model_file), firma=firma, error=None)
        return state["model"]

    cargar()

    @app.get("/health")
    def health():
        return {"status": "ok", "model_loaded": cargar() is not None}

    @app.post("/predict")
    def predict(body: PredictIn):
        m = cargar()
        if m is None:
            raise HTTPException(503, state["error"] or "No hay modelo entrenado")
        pipe = m["pipeline"]
        # Un reference_datetime sin zona horaria (naive) se interpreta como UTC (R7).
        X = build_features([body.vehicle_code], [body.reference_datetime.isoformat()], [body.origin_zone])
        proba = pipe.predict_proba(X)[0]
        pares = sorted(zip(pipe.classes_, (float(p) for p in proba)), key=lambda t: -t[1])
        return {
            "predicted_zone": pares[0][0],
            "probabilities": {z: p for z, p in pares},
            "alternatives": [{"zone": z, "probability": p} for z, p in pares[1:4]],
            "model_version": m["model_version"],
        }

    @app.get("/metrics")
    def metrics():
        f = mdir / "metrics.json"
        if not f.exists():
            raise HTTPException(503, "No hay modelo entrenado")
        return json.loads(f.read_text())

    # ------------------------------------------------------------ pronostico de demanda por ubicacion
    def _paquete():
        try:
            paq = demanda()
        except integridad.ModeloNoVerificado as exc:
            raise HTTPException(503, str(exc))
        if paq is None:
            raise HTTPException(503, "No hay modelo de demanda entrenado (python -m mlsvc.demanda.train)")
        return paq

    def _prediccion(paq):
        """Prediccion del servidor si corresponde al modelo cargado; si no, None (se usa la del paquete)."""
        try:
            pred = prediccion()
        except Exception:
            return None
        if pred is None or paq is None or pred.get("model_version_entreno") != paq["model_version"]:
            return None
        return pred

    @app.get("/demanda/health")
    def demanda_health():
        try:
            paq = demanda()
        except Exception as exc:       # p. ej. guardado con otra version de scikit-learn o lightgbm
            return {"status": "error", "model_loaded": False, "model_version": None,
                    "aviso": "No se pudo cargar models/demanda.joblib (%s: %s). Reentrene en local con la imagen "
                             "del perfil benchmark y vuelva a subirlo." % (type(exc).__name__, exc)}
        if paq is None:
            return {"status": "sin_modelo", "model_loaded": False, "model_version": None,
                    "aviso": "Falta models/demanda.joblib: el modelo se entrena en local (mlsvc.demanda.train) y "
                             "se sube con el repo. Este servidor no entrena."}
        from .demanda.predecir import comprobar_versiones
        difs = comprobar_versiones(paq)
        pred = _prediccion(paq)
        out = {"status": "ok" if not difs else "versiones_distintas", "model_loaded": True,
               "model_version": paq["model_version"], "modelo": paq["modelo"], "unidad_espacial": paq["unidad"],
               "versiones_entreno": paq.get("versiones"), "ultimo_dia_entreno": paq.get("ultimo_dia"),
               "prediccion_servidor": None if pred is None else {
                   "ultimo_dia": pred["ultimo_dia"], "generado_utc": pred["generado_utc"],
                   "model_version": pred["model_version"]}}
        if difs:
            out["aviso"] = "Versiones distintas a las del entrenamiento: " + "; ".join(difs)
        elif pred is None:
            out["aviso"] = ("Sin pronostico con los datos de este servidor: corra `python -m mlsvc.demanda.predecir` "
                            "(servicio ml-predecir). Mientras tanto se sirve el pronostico hecho en local.")
        return out

    @app.post("/demanda/predict")
    def demanda_predict(body: DemandaIn):
        paq = _paquete()
        pred = _prediccion(paq)
        prods = paq["productos"]
        if body.producto_sk is not None:
            # producto_sk de ESTE DWH: con prediccion del servidor se traduce al del modelo
            local = {v: k for k, v in (pred or {}).get("a_servidor", {}).items()}.get(body.producto_sk,
                                                                                     body.producto_sk)
            fila = prods[prods["producto_sk"] == local]
        else:
            fila = prods[prods["producto_id_odoo"] == body.producto_id]
        if fila.empty and pred is not None and pred.get("productos") is not None:
            # producto que el modelo no vio, pero con ventas en este servidor: el pronostico del servidor lo incluye
            nuevos = pred["productos"]
            if body.producto_sk is not None:
                fila = nuevos[nuevos["producto_sk"] == local]
            else:
                fila = nuevos[nuevos["producto_id_odoo"] == body.producto_id]
        if fila.empty:
            raise HTTPException(404, "El producto no tiene ventas en el historico del modelo")
        fila = fila.iloc[0]
        if body.unidad_id is not None:
            unidad = body.unidad_id
        else:
            unidad = str(paq["asignador"].asignar_con_limite([body.lat], [body.lon])[0])
        uid = "%s|%s" % (int(fila["producto_sk"]), unidad)
        pron = pred["pronostico"] if pred is not None else paq["pronostico"]
        serie = pron[pron["unique_id"] == uid].sort_values("ds").head(body.horizonte)
        sin_historial = serie.empty
        if sin_historial:          # el producto nunca se vendio en esa unidad: demanda esperada 0
            fechas = sorted(pron["ds"].unique())[:body.horizonte]
            dias = [{"fecha": str(pd_fecha(f)), "unidades": 0.0, "p10": 0.0, "p90": 0.0} for f in fechas]
        else:
            dias = [{"fecha": str(pd_fecha(r.ds)), "unidades": round(float(r.yhat), 2),
                     "p10": round(float(r.p10), 2), "p90": round(float(r.p90), 2)} for r in serie.itertuples()]
        centro = next((u for u in (pred or paq)["unidades"] if u["unidad_id"] == unidad), None)
        return {
            # un producto nuevo tiene clave negativa en el modelo: se devuelve la de este DWH
            "producto_sk": int(fila["producto_sk"]) if int(fila["producto_sk"]) >= 0
            else int((pred or {}).get("a_servidor", {}).get(int(fila["producto_sk"]), -int(fila["producto_sk"]))),
            "producto_id": int(fila["producto_id_odoo"]),
            "producto": fila["producto"], "categoria": fila["categoria"],
            "unidad_espacial": paq["unidad"], "unidad_id": unidad,
            "centro": None if centro is None else {"lat": centro["centro_lat"], "lon": centro["centro_lon"]},
            "sin_historial": sin_historial, "total_unidades": round(sum(d["unidades"] for d in dias), 2),
            "dias": dias, "modelo": paq["modelo"],
            "model_version": pred["model_version"] if pred is not None else paq["model_version"],
            "origen": "servidor" if pred is not None else "entrenamiento",
        }

    @app.get("/demanda/metrics")
    def demanda_metrics():
        f = mdir / "demanda_metrics.json"
        if not f.exists():
            raise HTTPException(503, "No hay modelo de demanda entrenado")
        return json.loads(f.read_text(encoding="utf-8"))

    @app.get("/demanda/comparativa")
    def demanda_comparativa():
        f = adir / "comparativa_modelos.json"
        if not f.exists():
            raise HTTPException(503, "No hay comparativa: corra python -m mlsvc.demanda.benchmark")
        return json.loads(f.read_text(encoding="utf-8"))

    @app.get("/demanda/unidades")
    def demanda_unidades():
        paq = _paquete()
        # Con prediccion del servidor: las unidades con los puntos exactos de este servidor (incluye las nuevas).
        pred = _prediccion(paq)
        return {"type": "FeatureCollection", "tipo": paq["unidad"], "features": [
            {"type": "Feature", "geometry": json.loads(u["geojson"]) if u["geojson"] else None,
             "properties": {"unidad_id": u["unidad_id"], "centro_lat": u["centro_lat"], "centro_lon": u["centro_lon"],
                            "lineas": u["lineas"]}} for u in (pred or paq)["unidades"]]}

    return app


def pd_fecha(valor):
    import pandas as pd
    return pd.Timestamp(valor).date()


app = create_app()
