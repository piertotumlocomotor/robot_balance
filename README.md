# Desafío 1 — Aprendizaje por Refuerzo II (FIUBA 2026)

Un agente **PPO** (Stable-Baselines3) aprende a mantener vertical un robot balanceador de dos ruedas,
en un simulador construido con los parámetros medidos del robot real (el mismo del Desafío 1 de RL I).
Se comparan **variantes de PPO**:

- **Experimento A (formulación):** acción discreta (9 niveles) · acción continua (política gaussiana) ·
  acción continua con randomización de dominio (torque del motor, ω₀ y retardo del actuador).
- **Experimento B (recorte):** ε = 0.05 / 0.2 / 0.5 / sin recorte, con las métricas internas de PPO.

[![Abrir en Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/piertotumlocomotor/robot_balance/blob/desafio1-rl2/rl2_desafio1_cesaryepez.ipynb)

## Archivos

| Archivo | Contenido |
|---|---|
| `rl2_desafio1_cesaryepez.ipynb` | Notebook autocontenido: corre en Google Colab de punta a punta |
| `entorno.py` | Simulador (Gymnasium): física, acción discreta o continua, retardo, randomización |
| `experimentos.py` | Entrena las 6 variantes con N semillas (en paralelo), evalúa robustez y genera las figuras |
| `test_entorno.py` | Verificación del simulador antes de entrenar |

## Ejecutar

En Colab: botón de arriba → *Entorno de ejecución → Ejecutar todas* (entorno CPU).

En local:

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python test_entorno.py
.venv/bin/python experimentos.py --rapido          # 2 semillas, 100 000 pasos
.venv/bin/python experimentos.py --semillas 5      # experimento del informe (≈ 30 min con 8 núcleos)
```

## Supuestos

- El torque del motor con el driver nuevo no se pudo medir. Se usa el torque medido con el driver
  anterior × **1.4** (rango físico 1.0–1.6). Ese rango es el que se randomiza y se evalúa.
- El retardo del actuador (0–20 ms en la randomización, 0–50 ms en la evaluación) es un supuesto
  de diseño, no una medición.
