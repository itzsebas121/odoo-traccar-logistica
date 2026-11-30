# Comparativa de modelos de pronóstico de demanda por ubicación

Corrida `20261130T013944Z`. Backtest con origen móvil: 3 cortes de 7 días al final del histórico, mismas series (producto × unidad espacial) y mismos cortes para todos los modelos.

**Métrica principal: WAPE 7d** (error absoluto del total de los 7 días de cada serie / unidades reales; menor es mejor). **7d zona / 7d total**: el mismo error tras sumar las predicciones a producto × zona del DWH y a producto; es el nivel común para comparar unidades espaciales de distinto tamaño. **Mejora %**: cuánto baja el WAPE 7d frente al mejor baseline de la misma unidad. WAPE día = el error día a día: **no decide**, porque un modelo que predice casi cero gana ahí con conteos ralos (se le ve en el sesgo, cerca de −1). MASE < 1: menos error que repetir la semana anterior. Sesgo > 0: sobreestima.

## Modelo elegido

**lightgbm_tweedie** (ml_arboles, librería lightgbm) con unidad espacial **h3:8**, procedencia REAL: WAPE 7d 0.728 (zona 0.386, total 0.169), mejora 4.7 % sobre el mejor baseline, WAPE diario 1.163, MAE 0.194, MASE 0.912, sesgo -0.067.

**Por qué:** lightgbm_tweedie mejora 4.7 % el WAPE 7d del mejor baseline de su unidad; unidad h3:8 elegida por el WAPE 7d a nivel zona (0.386).

Regla: cada modelo se compara con el **mejor baseline** de su unidad y procedencia. Es elegible si baja el WAPE 7d al menos 3 %, su |sesgo| es ≤ 0.50 y se puede servir sin reentrenar (modelo tabular global: el servidor solo predice); entre los elegibles gana el de menor WAPE 7d (a menos de 2 %, el más rápido). Si ninguno lo es, se elige el baseline. La unidad se elige entre las basadas en coordenadas (H3, KMeans, DBSCAN) por el WAPE 7d a nivel zona (a menos de 2 %, la de más series); la zona del DWH es la referencia.

## REAL · unidad h3:8

| # | Modelo | Familia | Librería | WAPE 7d | 7d zona | 7d total | Mejora % | WAPE día | MAE | RMSE | MASE | Sesgo | Seg. | MB deps | Estado |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | lightgbm_tweedie ⭐ | ml_arboles | lightgbm | 0.728 | 0.386 | 0.169 | 4.7 | 1.163 | 0.194 | 0.593 | 0.912 | -0.067 | 24.3 | 11 | ok |
| 2 | hist_gb_poisson | ml_arboles | scikit-learn | 0.760 | 0.396 | 0.166 | 0.4 | 1.223 | 0.204 | 0.601 | 0.959 | -0.000 | 31.5 | 196 | ok |
| 3 | media_dia_semana_8 | baseline | propio (numpy) | 0.764 | 0.402 | 0.172 | 0.0 | 1.149 | 0.192 | 0.604 | 0.901 | 0.008 | 0.1 | 0 | ok |
| 4 | random_forest | ml_arboles | scikit-learn | 0.788 | 0.414 | 0.187 | -3.2 | 1.267 | 0.212 | 0.598 | 0.993 | 0.078 | 48.4 | 196 | ok |
| 5 | media_movil_28 | baseline | propio (numpy) | 0.790 | 0.424 | 0.175 | -3.4 | 1.564 | 0.261 | 0.711 | 1.226 | 0.007 | 0.1 | 0 | ok |
| 6 | ridge | ml_lineal | scikit-learn | 0.790 | 0.413 | 0.173 | -3.5 | 1.315 | 0.220 | 0.609 | 1.031 | 0.071 | 16.4 | 196 | ok |
| 7 | mlp | deep_learning | scikit-learn | 0.834 | 0.425 | 0.196 | -9.1 | 1.335 | 0.223 | 0.605 | 1.047 | 0.088 | 67.9 | 196 | ok |
| 8 | poisson_glm | ml_lineal | scikit-learn | 0.886 | 0.484 | 0.254 | -16.1 | 1.385 | 0.231 | 0.694 | 1.086 | -0.058 | 35.5 | 196 | ok |
| 9 | estacional_7 | baseline | propio (numpy) | 0.947 | 0.526 | 0.218 | -24.0 | 1.345 | 0.225 | 0.842 | 1.055 | 0.021 | 0.1 | 0 | ok |
| 10 | naive | baseline | propio (numpy) | 1.552 | 1.090 | 0.435 | -103.2 | 1.677 | 0.280 | 0.993 | 1.315 | 0.111 | 0.1 | 0 | ok |

## REAL · unidad kmeans

| # | Modelo | Familia | Librería | WAPE 7d | 7d zona | 7d total | Mejora % | WAPE día | MAE | RMSE | MASE | Sesgo | Seg. | MB deps | Estado |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | lightgbm_tweedie | ml_arboles | lightgbm | 0.363 | 0.362 | 0.164 | 2.8 | 0.814 | 0.650 | 1.362 | 0.852 | -0.022 | 7.6 | 11 | ok |
| 2 | mlp | deep_learning | scikit-learn | 0.366 | 0.365 | 0.174 | 2.1 | 0.835 | 0.667 | 1.349 | 0.873 | 0.024 | 20.6 | 196 | ok |
| 3 | random_forest | ml_arboles | scikit-learn | 0.372 | 0.371 | 0.175 | 0.5 | 0.841 | 0.671 | 1.362 | 0.880 | 0.033 | 10.4 | 196 | ok |
| 4 | hist_gb_poisson | ml_arboles | scikit-learn | 0.373 | 0.372 | 0.169 | 0.2 | 0.835 | 0.667 | 1.363 | 0.874 | 0.016 | 7.0 | 196 | ok |
| 5 | media_dia_semana_8 | baseline | propio (numpy) | 0.373 | 0.373 | 0.172 | 0.0 | 0.809 | 0.646 | 1.365 | 0.846 | 0.008 | 0.0 | 0 | ok |
| 6 | ridge | ml_lineal | scikit-learn | 0.378 | 0.377 | 0.169 | -1.1 | 0.880 | 0.703 | 1.378 | 0.921 | 0.052 | 3.4 | 196 | ok |
| 7 | media_movil_28 | baseline | propio (numpy) | 0.396 | 0.395 | 0.175 | -6.0 | 1.057 | 0.844 | 1.615 | 1.106 | 0.007 | 0.0 | 0 | ok |
| 8 | poisson_glm | ml_lineal | scikit-learn | 0.449 | 0.447 | 0.258 | -20.2 | 0.927 | 0.740 | 1.505 | 0.970 | -0.037 | 24.4 | 196 | ok |
| 9 | estacional_7 | baseline | propio (numpy) | 0.489 | 0.488 | 0.218 | -31.0 | 1.031 | 0.824 | 1.912 | 1.079 | 0.021 | 0.0 | 0 | ok |
| 10 | naive | baseline | propio (numpy) | 1.046 | 1.045 | 0.435 | -180.0 | 1.281 | 1.023 | 2.207 | 1.341 | 0.111 | 0.0 | 0 | ok |

## REAL · unidad dbscan

| # | Modelo | Familia | Librería | WAPE 7d | 7d zona | 7d total | Mejora % | WAPE día | MAE | RMSE | MASE | Sesgo | Seg. | MB deps | Estado |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | lightgbm_tweedie | ml_arboles | lightgbm | 0.361 | 0.361 | 0.166 | 2.8 | 0.804 | 0.647 | 1.366 | 0.847 | -0.025 | 10.4 | 11 | ok |
| 2 | random_forest | ml_arboles | scikit-learn | 0.366 | 0.366 | 0.171 | 1.3 | 0.833 | 0.670 | 1.366 | 0.877 | 0.031 | 7.3 | 196 | ok |
| 3 | hist_gb_poisson | ml_arboles | scikit-learn | 0.371 | 0.371 | 0.170 | 0.0 | 0.830 | 0.667 | 1.366 | 0.874 | 0.016 | 5.0 | 196 | ok |
| 4 | media_dia_semana_8 | baseline | propio (numpy) | 0.371 | 0.371 | 0.172 | 0.0 | 0.803 | 0.646 | 1.374 | 0.846 | 0.008 | 0.0 | 0 | ok |
| 5 | ridge | ml_lineal | scikit-learn | 0.374 | 0.374 | 0.169 | -0.6 | 0.873 | 0.702 | 1.387 | 0.919 | 0.052 | 3.2 | 196 | ok |
| 6 | mlp | deep_learning | scikit-learn | 0.376 | 0.376 | 0.181 | -1.2 | 0.839 | 0.675 | 1.372 | 0.884 | 0.025 | 23.1 | 196 | ok |
| 7 | media_movil_28 | baseline | propio (numpy) | 0.394 | 0.394 | 0.175 | -6.1 | 1.062 | 0.854 | 1.642 | 1.118 | 0.007 | 0.0 | 0 | ok |
| 8 | poisson_glm | ml_lineal | scikit-learn | 0.436 | 0.436 | 0.251 | -17.3 | 0.925 | 0.744 | 1.513 | 0.974 | -0.015 | 31.0 | 196 | ok |
| 9 | estacional_7 | baseline | propio (numpy) | 0.482 | 0.482 | 0.218 | -29.9 | 1.022 | 0.822 | 1.920 | 1.076 | 0.021 | 0.0 | 0 | ok |
| 10 | naive | baseline | propio (numpy) | 1.042 | 1.042 | 0.435 | -180.7 | 1.280 | 1.029 | 2.231 | 1.348 | 0.111 | 0.0 | 0 | ok |

## REAL · unidad zona

| # | Modelo | Familia | Librería | WAPE 7d | 7d zona | 7d total | Mejora % | WAPE día | MAE | RMSE | MASE | Sesgo | Seg. | MB deps | Estado |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | lightgbm_tweedie | ml_arboles | lightgbm | 0.390 | 0.390 | 0.167 | 5.3 | 0.859 | 0.600 | 1.244 | 0.855 | -0.045 | 9.3 | 11 | ok |
| 2 | mlp | deep_learning | scikit-learn | 0.404 | 0.404 | 0.170 | 1.8 | 0.891 | 0.622 | 1.252 | 0.886 | -0.000 | 18.4 | 196 | ok |
| 3 | hist_gb_poisson | ml_arboles | scikit-learn | 0.407 | 0.407 | 0.169 | 1.3 | 0.888 | 0.620 | 1.249 | 0.883 | 0.014 | 8.0 | 196 | ok |
| 4 | random_forest | ml_arboles | scikit-learn | 0.408 | 0.408 | 0.174 | 0.9 | 0.892 | 0.623 | 1.244 | 0.887 | 0.034 | 11.6 | 196 | ok |
| 5 | media_dia_semana_8 | baseline | propio (numpy) | 0.412 | 0.412 | 0.172 | 0.0 | 0.854 | 0.596 | 1.261 | 0.849 | 0.008 | 0.0 | 0 | ok |
| 6 | ridge | ml_lineal | scikit-learn | 0.417 | 0.417 | 0.169 | -1.2 | 0.939 | 0.656 | 1.269 | 0.934 | 0.050 | 3.6 | 196 | ok |
| 7 | media_movil_28 | baseline | propio (numpy) | 0.431 | 0.431 | 0.175 | -4.7 | 1.129 | 0.788 | 1.479 | 1.123 | 0.007 | 0.0 | 0 | ok |
| 8 | poisson_glm | ml_lineal | scikit-learn | 0.476 | 0.476 | 0.251 | -15.7 | 0.980 | 0.684 | 1.364 | 0.974 | -0.051 | 22.5 | 196 | ok |
| 9 | estacional_7 | baseline | propio (numpy) | 0.529 | 0.529 | 0.218 | -28.5 | 1.072 | 0.749 | 1.752 | 1.067 | 0.021 | 0.0 | 0 | ok |
| 10 | naive | baseline | propio (numpy) | 1.119 | 1.119 | 0.435 | -171.9 | 1.329 | 0.928 | 2.035 | 1.322 | 0.111 | 0.0 | 0 | ok |

## Familias de modelos

- **baseline**: Reglas simples sin aprendizaje: el piso que cualquier modelo debe superar.
- **intermitente**: Metodos clasicos para demanda con muchos dias en cero (Croston y variantes).
- **estadistico**: Modelos de series de tiempo por serie: suavizado exponencial, ARIMA, Prophet.
- **ml_lineal**: Regresiones globales (una para todas las series) con variables de calendario y rezagos.
- **ml_arboles**: Ensambles de arboles globales; manejan bien ceros, no linealidades e interacciones.
- **deep_learning**: Redes neuronales: MLP sobre las variables y redes de series (LSTM, N-BEATS, N-HiTS, TFT).
- **fundacional**: Modelo preentrenado con millones de series (zero-shot): no se entrena con estos datos.

## Modelos

- `naive` (propio (numpy)): Repite el ultimo dia observado.
- `estacional_7` (propio (numpy)): Mismo dia de la semana anterior (referencia para comparar: MASE y la regla de eleccion).
- `media_movil_28` (propio (numpy)): Media de los ultimos 28 dias.
- `media_dia_semana_8` (propio (numpy)): Media del mismo dia de la semana en las ultimas 8 semanas.
- `croston` (statsforecast): Croston clasico para demanda intermitente.
- `croston_sba` (statsforecast): Croston con correccion de sesgo de Syntetos-Boylan.
- `tsb` (statsforecast): Teunter-Syntetos-Babai (probabilidad de venta).
- `adida` (statsforecast): Agregacion temporal para demanda intermitente.
- `auto_ets` (statsforecast): Suavizado exponencial con estacionalidad semanal.
- `auto_arima` (statsforecast): ARIMA estacional elegido automaticamente.
- `prophet` (prophet): Tendencia + estacionalidad semanal + feriados de Ecuador (una regresion por serie).
- `ridge` (scikit-learn): Regresion lineal regularizada (global).
- `poisson_glm` (scikit-learn): Regresion de Poisson (conteos).
- `random_forest` (scikit-learn): Bosque aleatorio (global).
- `hist_gb_poisson` (scikit-learn): Gradient boosting por histogramas con perdida de Poisson.
- `xgboost_tweedie` (xgboost): XGBoost con perdida Tweedie (conteos con muchos ceros).
- `lightgbm_tweedie` (lightgbm): LightGBM con perdida Tweedie (el enfoque ganador del M5).
- `catboost_tweedie` (catboost): CatBoost con perdida Tweedie.
- `mlp` (scikit-learn): Red neuronal densa (perceptron multicapa) sobre las mismas variables.
- `lstm` (neuralforecast): Red recurrente LSTM (PyTorch).
- `nbeats` (neuralforecast): N-BEATS: bloques densos con descomposicion en tendencia y estacionalidad.
- `nhits` (neuralforecast): N-HiTS: N-BEATS jerarquico por frecuencias.
- `tft` (neuralforecast): Temporal Fusion Transformer (atencion).
- `chronos_bolt` (chronos-forecasting): Modelo fundacional preentrenado (zero-shot, sin entrenar con estos datos).
