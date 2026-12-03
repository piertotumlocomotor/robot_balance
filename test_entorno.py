"""
Verificaciones del entorno, antes de entrenar nada encima.
Correr:  python test_entorno.py
"""

import numpy as np
from gymnasium.utils.env_checker import check_env

from entorno import CAP, K_U, OMEGA0, THETA_UMBRAL, RobotBalanceadorEnv, planta


def test_api_gymnasium():
    for accion in ("continua", "discreta"):
        check_env(RobotBalanceadorEnv(accion), skip_render_check=True)
    check_env(RobotBalanceadorEnv("continua", aleatorizar=True), skip_render_check=True)
    print("OK  cumple la API de Gymnasium (continua, discreta y con randomización)")


def test_parametros():
    """K_U y θ_umbral coinciden con la cuenta a mano: sen θ = τ_max / (m·g·l)."""
    a_mano = np.degrees(1.4 * (0.0443 + 0.0339) / 160 * CAP / (0.1040 * 9.81))
    assert abs(np.degrees(THETA_UMBRAL) - a_mano) < 0.05
    print(f"OK  K_U = {K_U:.4f} rad/s²/duty, θ_umbral = {np.degrees(THETA_UMBRAL):.2f}° (a mano {a_mano:.2f}°)")
    for f in (1.0, 1.6):
        print(f"    con factor {f}: θ_umbral = {np.degrees(planta(f)['theta_umbral']):.2f}°, "
              f"zona muerta M1/M2 = {planta(f)['zm1']:.0f}/{planta(f)['zm2']:.0f} de duty")


def test_caida_libre():
    """Sin motor, θ(t) = θ₀·cosh(ω₀·t). Valida el integrador y el signo."""
    env = RobotBalanceadorEnv("continua")
    env.reset(seed=0, options={"theta0": np.radians(1.0)})
    for _ in range(30):                                   # 0.3 s con duty 0
        _, _, _, _, info = env.step(np.zeros(1, dtype=np.float32))
    esperado = np.radians(1.0) * np.cosh(OMEGA0 * 0.3)
    assert abs(info["theta"] - esperado) / esperado < 1e-2
    print(f"OK  caída libre: {np.degrees(info['theta']):.3f}° vs analítico {np.degrees(esperado):.3f}°")


def test_misma_fisica_que_rl1():
    """La acción discreta k y la continua equivalente (duty/121) dan la misma trayectoria."""
    from entorno import NIVELES_DUTY
    a, b = RobotBalanceadorEnv("discreta"), RobotBalanceadorEnv("continua")
    a.reset(seed=3); b.reset(seed=3)
    rng = np.random.default_rng(0)
    for _ in range(100):
        k = int(rng.integers(9))
        oa, ra, *_ = a.step(k)
        ob, rb, *_ = b.step(np.array([NIVELES_DUTY[k] / CAP], dtype=np.float32))
        assert np.allclose(oa, ob, atol=1e-5) and abs(ra - rb) < 1e-6   # float32 de la acción
    print("OK  acción discreta y continua equivalente: misma física y misma recompensa")


def test_retardo():
    """Con retardo d, la orden del paso t se aplica en el paso t+d."""
    env = RobotBalanceadorEnv("continua", retardo=2)
    env.reset(seed=0)
    us = [env.step(np.array([a], dtype=np.float32))[4]["u"] for a in (1.0, -1.0, 0.5, 0.0)]
    assert us == [0.0, 0.0, CAP, -CAP]
    print("OK  retardo de 2 pasos: el motor recibe", us)


def test_politicas_de_referencia():
    """Resoluble (un PD a mano sobrevive) y no trivial (al azar cae enseguida)."""
    env = RobotBalanceadorEnv("continua")

    def jugar(politica, n=50):
        largos = []
        for s in range(n):
            obs, _ = env.reset(seed=s)
            for paso in range(1, 501):
                obs, _, term, trunc, _ = env.step(politica(obs))
                if term or trunc:
                    break
            largos.append(paso if not term else paso - 500)   # negativo = cayó
        return np.array(largos)

    env.action_space.seed(0)
    azar = jugar(lambda o: env.action_space.sample())
    pd = jugar(lambda o: np.clip([-(4.5 * o[0] + 3.0 * o[1])], -1, 1).astype(np.float32))
    assert (pd == 500).all() and (azar < 0).all()
    print(f"OK  PD a mano: 50/50 episodios completos | al azar: cae siempre, "
          f"en {np.mean(azar + 500):.0f} pasos promedio")


if __name__ == "__main__":
    test_api_gymnasium()
    test_parametros()
    test_caida_libre()
    test_misma_fisica_que_rl1()
    test_retardo()
    test_politicas_de_referencia()
