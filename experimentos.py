"""
Experimentos del Desafío 1 de RL II: PPO (Stable-Baselines3) sobre el robot balanceador.

Experimento A, "formulación": ¿qué cambia en PPO al cambiar el problema que resuelve?
    PPO discreto       9 niveles de duty, la misma acción de RL I (política categórica)
    PPO continuo       duty continuo en [−121, 121] (política gaussiana)
    PPO continuo + DR  ídem, con randomización de dominio del torque del motor (sin medir)

Experimento B, "recorte": el hiperparámetro que define a PPO, ε (clip_range).
    ε = 0.05,  ε = 0.2 (el de SB3 y el paper; es "PPO continuo"),  ε = 0.5,  sin recorte

Cada variante se entrena con N semillas (un proceso por corrida, en paralelo) y se
evalúa con la política determinista (la media de la gaussiana / la acción más probable).

Correr:   python experimentos.py                (5 semillas, ≈ 20 min con 8 núcleos)
          python experimentos.py --rapido       (2 semillas, menos pasos; para Colab)
Salida:   figuras/*.png, resultados/resultados.json, resultados/modelos/*.zip
"""

import argparse
import json
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from multiprocessing import get_context

import matplotlib
matplotlib.use("Agg")                         # solo se guardan PNG (también en Colab)
import matplotlib.pyplot as plt
import numpy as np
from matplotlib.ticker import FuncFormatter

MILES = FuncFormatter(lambda x, _: f"{x / 1000:.0f}k" if x else "0")

from entorno import CAP, FACTOR_RANGO, NIVELES_DUTY, RETARDO_RANGO, RobotBalanceadorEnv

AQUI = os.path.dirname(os.path.abspath(__file__))
FIG, RES = os.path.join(AQUI, "figuras"), os.path.join(AQUI, "resultados")

# ---------------------------------------------------------------------------
# Variantes: entorno + hiperparámetros que cambian respecto de los de SB3
# ---------------------------------------------------------------------------
# Los de SB3 por defecto son los de la clase: n_steps=2048, batch_size=64, n_epochs=10,
# lr=3e-4, gamma=0.99, gae_lambda=0.95, clip_range=0.2, ent_coef=0, vf_coef=0.5.
VARIANTES = {
    "PPO discreto":      {"accion": "discreta", "aleatorizar": False, "hp": {}},
    "PPO continuo":      {"accion": "continua", "aleatorizar": False, "hp": {}},
    "PPO continuo + DR": {"accion": "continua", "aleatorizar": True,  "hp": {}},
    "ε = 0.05":          {"accion": "continua", "aleatorizar": False, "hp": {"clip_range": 0.05}},
    "ε = 0.5":           {"accion": "continua", "aleatorizar": False, "hp": {"clip_range": 0.5}},
    "sin recorte":       {"accion": "continua", "aleatorizar": False, "hp": {"clip_range": 1e6}},
}
EXP_FORMULACION = ["PPO discreto", "PPO continuo", "PPO continuo + DR"]
EXP_RECORTE = ["ε = 0.05", "PPO continuo", "ε = 0.5", "sin recorte"]
ETIQUETA_RECORTE = {"PPO continuo": "ε = 0.2 (base)"}

COLOR = {"PPO discreto": "tab:orange", "PPO continuo": "tab:blue", "PPO continuo + DR": "tab:green",
         "ε = 0.05": "tab:purple", "ε = 0.5": "tab:red", "sin recorte": "black", "PD a mano": "gray"}
VENTANA = 50                                  # episodios de la media móvil
UMBRAL = 450                                  # retorno que se considera "aprendido"
FACTORES = np.round(np.arange(0.8, 1.81, 0.1), 2)   # grilla de robustez: torque real del motor
RETARDOS = np.arange(0, 6)                          # y retardo del actuador [pasos de 10 ms]
ARCHIVO = {"PPO discreto": "ppo_discreto", "PPO continuo": "ppo_continuo", "PPO continuo + DR": "ppo_continuo_dr",
           "ε = 0.05": "ppo_eps005", "ε = 0.5": "ppo_eps05", "sin recorte": "ppo_sin_recorte"}
DIAGNOSTICOS = ("train/approx_kl", "train/clip_fraction", "train/entropy_loss",
                "train/explained_variance", "train/std")


def pasos_de_entrenamiento(rapido):
    return 100_000 if rapido else 200_000


# ---------------------------------------------------------------------------
# Políticas y evaluación (en lote: n episodios a la vez, una sola llamada a la red por paso)
# ---------------------------------------------------------------------------
def politica_pd(accion):
    """Controlador PD a mano (el de RL I), como referencia sin aprendizaje.
    Kp y Kd en unidades normalizadas de la observación. Recibe un lote de observaciones."""
    niveles = NIVELES_DUTY / CAP

    def pi(obs):
        a = np.clip(-(4.5 * obs[:, 0] + 3.0 * obs[:, 1]), -1, 1)
        if accion == "discreta":
            return np.argmin(np.abs(niveles[None, :] - a[:, None]), axis=1)
        return a[:, None].astype(np.float32)
    return pi


def politica_ppo(modelo):
    """La política determinista: media de la gaussiana o acción más probable."""
    return lambda obs: modelo.predict(obs, deterministic=True)[0]


def evaluar(politica, accion, n=100, semilla=10_000, **planta):
    """n episodios nuevos (semillas que no se usaron al entrenar), sin exploración,
    con la planta fijada por **planta (factor=, retardo=, omega0=)."""
    envs = [RobotBalanceadorEnv(accion, **planta) for _ in range(n)]
    obs = np.array([e.reset(seed=semilla + i)[0] for i, e in enumerate(envs)])
    vivo = np.ones(n, bool); cayo = np.zeros(n, bool)
    ret, u_prev = np.zeros(n), np.zeros(n)
    thetas, dus = [], []
    while vivo.any():
        acciones = politica(obs[vivo])
        for j, i in enumerate(np.nonzero(vivo)[0]):
            o, r, term, trunc, info = envs[i].step(acciones[j])
            obs[i] = o; ret[i] += r
            thetas.append(abs(info["theta"])); dus.append(abs(info["u"] - u_prev[i])); u_prev[i] = info["u"]
            if term or trunc:
                vivo[i] = False; cayo[i] = term
    return {"retorno": float(ret.mean()), "supervivencia": 100.0 * float(1 - cayo.mean()),
            "theta_medio_deg": float(np.degrees(np.mean(thetas))), "du_medio": float(np.mean(dus))}


def robustez(politica, accion, n=20):
    """Supervivencia y retorno en una grilla (factor de torque del motor × retardo del actuador)."""
    return [[evaluar(politica, accion, n=n, semilla=20_000, factor=f, retardo=d) for f in FACTORES]
            for d in RETARDOS]


def trayectoria(politica, accion, theta0_deg=3.0, factor=1.4, retardo=0):
    env = RobotBalanceadorEnv(accion, factor=factor, retardo=retardo)
    obs, _ = env.reset(seed=0, options={"theta0": np.radians(theta0_deg)})
    t, th, u = [0.0], [theta0_deg], [0.0]
    for k in range(1, env.max_pasos + 1):
        obs, _, term, trunc, info = env.step(politica(obs[None, :])[0])
        t.append(k * 0.01); th.append(np.degrees(info["theta"])); u.append(info["u"])
        if term or trunc:
            break
    return np.array(t), np.array(th), np.array(u)


def media_movil(x, w):
    x = np.asarray(x, dtype=float)
    return np.convolve(x, np.ones(w) / w, mode="valid") if len(x) >= w else np.array([])


# ---------------------------------------------------------------------------
# Una corrida (entrenar + evaluar), en un proceso aparte
# ---------------------------------------------------------------------------
def correr(tarea):
    nombre, semilla, rapido, n_eval = tarea
    import torch
    torch.set_num_threads(1)                  # un núcleo por proceso: el paralelismo es entre corridas
    from stable_baselines3 import PPO
    from stable_baselines3.common.callbacks import BaseCallback
    from stable_baselines3.common.monitor import Monitor

    class Diagnostico(BaseCallback):
        """Guarda las métricas internas de PPO (approx_kl, clip_fraction, ...) de cada
        actualización. SB3 las escribe en el logger al final de train(); al empezar el
        rollout siguiente todavía están ahí."""
        def __init__(self):
            super().__init__()
            self.filas = []

        def _on_rollout_start(self):
            v = self.model.logger.name_to_value
            if "train/approx_kl" in v:
                self.filas.append([self.num_timesteps] + [float(v.get(k, np.nan)) for k in DIAGNOSTICOS])

        def _on_step(self):
            return True

    cfg = VARIANTES[nombre]
    env = Monitor(RobotBalanceadorEnv(cfg["accion"], aleatorizar=cfg["aleatorizar"]))
    env.reset(seed=semilla)
    modelo = PPO("MlpPolicy", env, seed=semilla, device="cpu", verbose=0, **cfg["hp"])
    diag = Diagnostico()
    t0 = time.time()
    modelo.learn(pasos_de_entrenamiento(rapido), callback=diag)
    duracion = time.time() - t0

    rets = np.array(env.get_episode_rewards())
    pasos = np.cumsum(env.get_episode_lengths())
    pi = politica_ppo(modelo)
    ev = evaluar(pi, cfg["accion"], n=n_eval)
    mm = media_movil(rets, VENTANA)
    llega = np.nonzero(mm >= UMBRAL)[0]
    ev["pasos_hasta_umbral"] = float(pasos[VENTANA - 1 + llega[0]]) if len(llega) else float("nan")
    ev["minutos"] = duracion / 60
    rob = robustez(pi, cfg["accion"], n=10 if rapido else 20) if nombre in EXP_FORMULACION else None
    ruta = os.path.join(RES, "modelos", f"{ARCHIVO[nombre]}_s{semilla}.zip")
    modelo.save(ruta)
    return nombre, semilla, pasos, rets, np.array(diag.filas), ev, rob, ruta


# ---------------------------------------------------------------------------
# Figuras
# ---------------------------------------------------------------------------
def _banda(ax, curvas, color, etiqueta, ymax=None, log=False):
    """Media entre semillas (línea) ± 1 desvío (banda), interpolando a una grilla común.
    Con log=True se promedia el logaritmo (media geométrica), para escalas logarítmicas."""
    curvas = [(x, y) for x, y in curvas if len(x) > 1]
    grilla = np.linspace(max(x[0] for x, _ in curvas), min(x[-1] for x, _ in curvas), 300)
    ys = np.array([np.interp(grilla, x, y) for x, y in curvas])
    if log:
        ys = np.log10(np.maximum(ys, 1e-8))
    media, desvio = ys.mean(axis=0), ys.std(axis=0)
    inf, sup = media - desvio, media + desvio
    if log:
        media, inf, sup = 10 ** media, 10 ** inf, 10 ** sup
    if ymax is not None:
        sup = np.minimum(sup, ymax)
    ax.fill_between(grilla, inf, sup, color=color, alpha=0.18)
    ax.plot(grilla, media, color=color, lw=2, label=etiqueta)


def graficar_convergencia(corridas, nombres, eje, archivo, titulo, etiquetas=None):
    etiquetas = etiquetas or {}
    fig, ax = plt.subplots(figsize=(8, 4.5))
    for nombre in nombres:
        curvas = []
        for pasos, rets in corridas[nombre]:
            mm = media_movil(rets, VENTANA)
            x = np.arange(VENTANA, len(rets) + 1) if eje == "episodios" else pasos[VENTANA - 1:]
            curvas.append((x, mm))
        _banda(ax, curvas, COLOR[nombre], f"{etiquetas.get(nombre, nombre)} ({len(curvas)} semillas)", 500)
    ax.axhline(500, color="gray", ls=":", lw=1)
    ax.axhline(UMBRAL, color="gray", ls="--", lw=0.8)
    ax.set_xlabel("Episodio" if eje == "episodios" else "Pasos de entorno (10 ms c/u)")
    ax.set_ylabel(f"Retorno por episodio (media móvil {VENTANA})")
    ax.set_ylim(0, 520); ax.grid(alpha=0.3); ax.legend(loc="lower right", fontsize=9)
    if eje == "pasos":
        ax.xaxis.set_major_formatter(MILES)
    ax.set_title(titulo)
    plt.tight_layout(); plt.savefig(os.path.join(FIG, archivo), dpi=150); plt.close()


def graficar_diagnostico(diags, nombres, archivo, etiquetas=None):
    """Lo que PPO controla por dentro: cuánto se mueve la política en cada actualización."""
    etiquetas = etiquetas or {}
    paneles = [(1, "KL aproximada (política vieja → nueva), media geométrica", True),
               (2, "Fracción de muestras recortadas", False),
               (5, "Desvío σ de la gaussiana (exploración)", False),
               (4, "Varianza explicada por el crítico", False)]
    fig, axs = plt.subplots(2, 2, figsize=(10, 6.5))
    for ax, (col, titulo, logy) in zip(axs.flat, paneles):
        for nombre in nombres:
            curvas = [(d[:, 0], d[:, col]) for d in diags[nombre] if len(d)]
            _banda(ax, curvas, COLOR[nombre], etiquetas.get(nombre, nombre), log=logy)
        ax.set_title(titulo, fontsize=10); ax.grid(alpha=0.3)
        if logy:
            ax.set_yscale("log")
        ax.set_xlabel("Pasos de entorno"); ax.xaxis.set_major_formatter(MILES)
    axs[1, 1].set_ylim(-0.2, 1.05)
    axs[0, 0].legend(fontsize=8)
    plt.tight_layout(); plt.savefig(os.path.join(FIG, archivo), dpi=150); plt.close()


def _grilla(lista, clave):
    """lista de semillas → arreglo (semilla, retardo, factor) con la métrica pedida."""
    return np.array([[[e[clave] for e in fila] for fila in r] for r in lista])


def graficar_robustez(rob, archivo):
    """Cortes de la grilla: variando el torque (sin retardo) y variando el retardo (torque nominal)."""
    i14 = int(np.argmin(np.abs(FACTORES - 1.4)))
    fig, axs = plt.subplots(1, 2, figsize=(11, 4))
    for nombre, lista in rob.items():
        g = _grilla(lista, "supervivencia")
        estilo = dict(color=COLOR[nombre], lw=1.8, ms=4, label=nombre, ls="--" if nombre == "PD a mano" else "-")
        for ax, x, ys in ((axs[0], FACTORES, g[:, 0, :]), (axs[1], RETARDOS * 10, g[:, :, i14])):
            m, sd = ys.mean(axis=0), ys.std(axis=0)
            ax.plot(x, m, marker="o", **estilo)
            ax.fill_between(x, m - sd, m + sd, color=COLOR[nombre], alpha=0.12)
    axs[0].axvspan(*FACTOR_RANGO, color="green", alpha=0.07, label="rango sorteado en DR")
    axs[0].axvline(1.4, color="gray", ls=":", lw=1)
    axs[1].axvspan(RETARDO_RANGO[0] * 10, RETARDO_RANGO[1] * 10, color="green", alpha=0.07)
    axs[0].set_xlabel("Factor de torque real del driver (nominal 1.4), sin retardo")
    axs[1].set_xlabel("Retardo del actuador [ms], torque nominal")
    for ax in axs:
        ax.set_ylabel("Episodios sin caer [%]"); ax.grid(alpha=0.3); ax.set_ylim(-3, 103)
    axs[0].legend(fontsize=8, loc="lower right")
    fig.suptitle("Robustez: el mismo agente evaluado en plantas distintas de la de entrenamiento")
    plt.tight_layout(); plt.savefig(os.path.join(FIG, archivo), dpi=150); plt.close()


def graficar_mapa_robustez(rob, archivo):
    """Supervivencia en toda la grilla torque × retardo, un mapa por agente."""
    fig, axs = plt.subplots(1, len(rob), figsize=(3.3 * len(rob), 3.4), sharey=True)
    for ax, (nombre, lista) in zip(axs, rob.items()):
        g = _grilla(lista, "supervivencia").mean(axis=0)
        im = ax.imshow(g, origin="lower", aspect="auto", cmap="RdYlGn", vmin=0, vmax=100,
                       extent=[FACTORES[0] - 0.05, FACTORES[-1] + 0.05, -5, RETARDOS[-1] * 10 + 5])
        for d, fila in enumerate(g):
            for k, v in enumerate(fila):
                ax.text(FACTORES[k], d * 10, f"{v:.0f}", ha="center", va="center", fontsize=6)
        ax.add_patch(plt.Rectangle((FACTOR_RANGO[0], RETARDO_RANGO[0] * 10 - 5),
                                   FACTOR_RANGO[1] - FACTOR_RANGO[0], (RETARDO_RANGO[1] - RETARDO_RANGO[0]) * 10 + 10,
                                   fill=False, ec="black", lw=1.2, ls="--"))
        ax.set_title(nombre, fontsize=10); ax.set_xlabel("factor de torque")
    axs[0].set_ylabel("retardo [ms]")
    fig.colorbar(im, ax=axs, shrink=0.85, label="episodios sin caer [%]")
    fig.suptitle("Supervivencia en plantas distintas (recuadro: rango sorteado en la randomización)", fontsize=10)
    plt.savefig(os.path.join(FIG, archivo), dpi=150, bbox_inches="tight"); plt.close()


def graficar_trayectorias(politicas, archivo):
    fig, axs = plt.subplots(2, 2, figsize=(11, 6), sharex=True)
    for col, factor in enumerate((1.4, 1.0)):
        for nombre, (pi, accion) in politicas.items():
            t, th, u = trayectoria(pi, accion, factor=factor)
            axs[0, col].plot(t, th, color=COLOR[nombre], lw=1.2, label=nombre)
            axs[1, col].step(t, u, where="post", color=COLOR[nombre], lw=0.7)
        axs[0, col].set_title(f"Desde θ₀ = 3°, factor de torque {factor}"
                              + (" (nominal)" if factor == 1.4 else " (motor débil)"), fontsize=10)
        axs[1, col].set_xlabel("t [s]")
        for ax in axs[:, col]:
            ax.grid(alpha=0.3)
    axs[0, 0].set_ylabel("θ [°]"); axs[1, 0].set_ylabel("duty"); axs[0, 0].legend(fontsize=8)
    for ax in axs[0]:
        ax.set_ylim(-11, 11)
    plt.tight_layout(); plt.savefig(os.path.join(FIG, archivo), dpi=150); plt.close()


# ---------------------------------------------------------------------------
def main(n_semillas=5, rapido=False, procesos=None):
    os.makedirs(FIG, exist_ok=True)
    os.makedirs(os.path.join(RES, "modelos"), exist_ok=True)
    semillas = list(range(2 if rapido else n_semillas))
    n_eval = 30 if rapido else 100
    nucleos = os.cpu_count() or 2
    procesos = procesos or (nucleos if nucleos <= 4 else nucleos - 1)   # Colab: 2 núcleos, usar los dos
    nombres = list(dict.fromkeys(EXP_FORMULACION + EXP_RECORTE))

    # 1) Entrenar y evaluar, todas las corridas en paralelo ---------------------
    tareas = [(n, s, rapido, n_eval) for s in semillas for n in nombres]
    print(f"{len(tareas)} corridas de {pasos_de_entrenamiento(rapido):,} pasos en {procesos} procesos...", flush=True)
    t0 = time.time()
    with ProcessPoolExecutor(procesos, mp_context=get_context("spawn")) as pool:
        futuros = [pool.submit(correr, t) for t in tareas]
        for hechas, fut in enumerate(as_completed(futuros), 1):
            nombre, semilla, _, _, _, ev, _, _ = fut.result()
            print(f"  [{hechas:2d}/{len(tareas)}] {nombre:18s} semilla {semilla}: retorno {ev['retorno']:6.1f}, "
                  f"sobrevive {ev['supervivencia']:5.1f}%  ({(time.time() - t0) / 60:.1f} min)", flush=True)
        salidas = sorted((f.result() for f in futuros), key=lambda o: (nombres.index(o[0]), o[1]))

    corridas = {n: [] for n in nombres}
    diags = {n: [] for n in nombres}
    evaluaciones = {n: [] for n in nombres}
    rob = {n: [] for n in EXP_FORMULACION}
    rutas = {n: [] for n in nombres}
    for nombre, semilla, pasos, rets, diag, ev, r, ruta in salidas:
        corridas[nombre].append((pasos, rets))
        diags[nombre].append(diag)
        evaluaciones[nombre].append(ev)
        rutas[nombre].append(ruta)
        if r is not None:
            rob[nombre].append(r)

    # Referencia sin aprendizaje: el PD de RL I con acción continua
    evaluaciones["PD a mano"] = [evaluar(politica_pd("continua"), "continua", n=n_eval)]
    rob["PD a mano"] = [robustez(politica_pd("continua"), "continua", n=10 if rapido else 20)]

    # Mejor semilla de cada agente del experimento A (para trayectorias); el resto se borra
    from stable_baselines3 import PPO
    politicas = {"PD a mano": (politica_pd("continua"), "continua")}
    for nombre in nombres:
        mejor = int(np.argmax([e["retorno"] for e in evaluaciones[nombre]]))
        for i, ruta in enumerate(rutas[nombre]):
            if i != mejor:
                os.remove(ruta)
        if nombre in EXP_FORMULACION:
            politicas[nombre] = (politica_ppo(PPO.load(rutas[nombre][mejor], device="cpu")),
                                 VARIANTES[nombre]["accion"])

    # 2) Tabla: media ± desvío entre semillas ----------------------------------
    print(f"\nEvaluación determinista ({n_eval} episodios nuevos por semilla, planta nominal), "
          f"media ± desvío entre {len(semillas)} semillas:")
    tabla = {}
    for nombre, evs in evaluaciones.items():
        fila = {}
        for k in ("retorno", "supervivencia", "theta_medio_deg", "du_medio", "pasos_hasta_umbral", "minutos"):
            vals = [e[k] for e in evs if k in e and np.isfinite(e[k])]
            fila[k] = (float(np.mean(vals)), float(np.std(vals)), len(vals)) if vals else None
        tabla[nombre] = fila
        f = lambda k, fmt: "—" if fila[k] is None else f"{fila[k][0]:{fmt}} ± {fila[k][1]:{fmt}}"
        print(f"  {nombre:18s} retorno {f('retorno', '.1f'):>14s} | sobrevive {f('supervivencia', '.1f'):>12s}% | "
              f"|θ| {f('theta_medio_deg', '.2f'):>12s}° | |Δduty| {f('du_medio', '.1f'):>12s} | "
              f"pasos hasta {UMBRAL}: {f('pasos_hasta_umbral', '.0f')}")

    print("\nRobustez: supervivencia % (media entre semillas). Filas: retardo [ms]; columnas: factor de torque")
    tabla_rob = {}
    for nombre, lista in rob.items():
        sup, ret = _grilla(lista, "supervivencia").mean(axis=0), _grilla(lista, "retorno").mean(axis=0)
        tabla_rob[nombre] = {"supervivencia": sup.tolist(), "retorno": ret.tolist()}
        print(f"  {nombre}\n  {'':>6s}" + "".join(f"{f:>6.1f}" for f in FACTORES))
        for d, fila in zip(RETARDOS, sup):
            print(f"  {d * 10:>4d}ms" + "".join(f"{v:6.0f}" for v in fila))

    # Curvas crudas, para poder rehacer las figuras sin reentrenar
    curvas = {}
    for n in nombres:
        for s_, ((pasos, rets), d) in enumerate(zip(corridas[n], diags[n])):
            clave = f"{ARCHIVO[n]}__s{s_}"
            curvas[clave + "__pasos"], curvas[clave + "__rets"], curvas[clave + "__diag"] = pasos, rets, d
    np.savez_compressed(os.path.join(RES, "curvas_rapido.npz" if rapido else "curvas.npz"), **curvas)

    # 3) Figuras ----------------------------------------------------------------
    graficar_convergencia(corridas, EXP_FORMULACION, "pasos", "a_convergencia_pasos.png",
                          "Experimento A — retorno vs pasos (media ± desvío entre semillas)")
    graficar_convergencia(corridas, EXP_FORMULACION, "episodios", "a_convergencia_episodios.png",
                          "Experimento A — retorno vs episodios (media ± desvío entre semillas)")
    graficar_robustez(rob, "a_robustez.png")
    graficar_mapa_robustez(rob, "a_mapa_robustez.png")
    graficar_trayectorias(politicas, "a_trayectorias.png")
    graficar_convergencia(corridas, EXP_RECORTE, "pasos", "b_convergencia_recorte.png",
                          "Experimento B — efecto del recorte ε (PPO continuo)", ETIQUETA_RECORTE)
    graficar_diagnostico(diags, EXP_RECORTE, "b_diagnostico_recorte.png", ETIQUETA_RECORTE)
    graficar_diagnostico(diags, EXP_FORMULACION[1:], "a_diagnostico.png")

    nombre_json = "resultados_rapido.json" if rapido else "resultados.json"
    with open(os.path.join(RES, nombre_json), "w") as fh:
        json.dump({"semillas": semillas, "n_eval": n_eval, "umbral": UMBRAL,
                   "pasos": pasos_de_entrenamiento(rapido), "factores": FACTORES.tolist(),
                   "retardos_ms": (RETARDOS * 10).tolist(),
                   "variantes": {n: {**VARIANTES[n], "hp": {k: v for k, v in VARIANTES[n]["hp"].items()}}
                                 for n in nombres},
                   "evaluacion": tabla, "robustez": tabla_rob, "por_semilla": evaluaciones},
                  fh, indent=1, ensure_ascii=False)
    print(f"\nListo en {(time.time() - t0) / 60:.1f} min. Figuras en", FIG)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--semillas", type=int, default=5)
    ap.add_argument("--rapido", action="store_true")
    ap.add_argument("--procesos", type=int, default=None)
    a = ap.parse_args()
    main(a.semillas, a.rapido, a.procesos)
    sys.stdout.flush()
    # En macOS el proceso auxiliar de multiprocessing a veces no termina y deja
    # colgado el cierre del intérprete; todo ya está guardado, se sale directo.
    os._exit(0)
