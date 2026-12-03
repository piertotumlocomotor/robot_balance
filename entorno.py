"""
Entorno del robot balanceador para el Desafío 1 de Aprendizaje por Refuerzo II (PPO).

Es el MISMO simulador del Desafío 1 de RL I (planta nueva: 2× BTS7960 + chasis de
balsa), con dos extensiones que necesita PPO:

  1. Acción CONTINUA (opcional): el duty se elige en [−121, +121] y no entre 9 niveles.
     PPO lo resuelve con una política gaussiana; DQN no podía (necesita un max sobre
     acciones finitas).
  2. Randomización de dominio (opcional): en cada episodio se sortean los parámetros
     inciertos de la planta. El más importante es el torque del motor con el driver
     nuevo, que NO se midió (ver sección 1).

Modelo: péndulo invertido linealizado de 1 grado de libertad.

    J·θ̈ = m·g·l·θ + τ_motor(u)      →      θ̈ = ω₀²·θ + K_U·k(|u|)·u

    θ    inclinación del cuerpo [rad], 0 = vertical
    u    duty de PWM común a los dos motores (−121 … +121)
    k()  fracción del torque disponible según la zona muerta de cada motor

Lo que el modelo NO incluye: posición/velocidad de las ruedas, fuerza
contraelectromotriz, juego de la reductora, dinámica eléctrica del motor.
"""

import gymnasium as gym
import numpy as np
from gymnasium import spaces

# ---------------------------------------------------------------------------
# 1. Parámetros físicos (idénticos a RL I; fuente: CLAUDE.md del proyecto)
# ---------------------------------------------------------------------------
OMEGA0 = 8.0            # rad/s   frecuencia natural, medida ±0.1 (registro §7.22)
OMEGA0_INCERT = 0.1     # rad/s   incertidumbre de la medición
J = 0.0159              # kg·m²   momento de inercia respecto del eje (§7.23)
M_L = 0.1040            # kg·m    masa × distancia al centro de masa (§7.23)

# NO medido: el torque del motor con el driver nuevo (el ESP32 se dañó antes del
# ensayo). Se parte del torque medido con balanza con el driver viejo, dos motores
# en brake (§7.20): 0.0443 + 0.0339 N·m a duty 160. El BTS7960 (MOSFET) no tiene la
# caída de ~3 V del L298N, así que entrega más torque al mismo duty:
# entre 1.0× (pesimista) y 1.6× (optimista). Valor nominal del proyecto: 1.4×.
FACTOR_DRIVER = 1.4
FACTOR_RANGO = (1.0, 1.6)
TORQUE_VIEJO_POR_DUTY = (0.0443 + 0.0339) / 160                # N·m por unidad de duty
ZONA_MUERTA_VIEJA = (92.0, 102.0)                              # duty, M1 y M2, driver viejo
PROP_M1 = 0.0443 / (0.0443 + 0.0339)                           # M1 aporta el 57% del torque
CAP = 121               # duty máximo: 6 V del motor / 12.6 V de batería llena (§8.5)


def planta(factor=FACTOR_DRIVER, omega0=OMEGA0):
    """Parámetros derivados para un factor de driver dado.
    La zona muerta es un umbral de tensión: se achica en la misma proporción."""
    k_u = factor * TORQUE_VIEJO_POR_DUTY / J                   # rad/s² por unidad de duty
    return {"factor": factor, "omega0": omega0, "k_u": k_u,
            "zm1": ZONA_MUERTA_VIEJA[0] / factor, "zm2": ZONA_MUERTA_VIEJA[1] / factor,
            "theta_umbral": k_u * CAP / omega0**2}             # ángulo máximo recuperable [rad]


NOMINAL = planta()
K_U = NOMINAL["k_u"]                    # ≈ 0.043
THETA_UMBRAL = NOMINAL["theta_umbral"]  # ≈ 4.7°

# ---------------------------------------------------------------------------
# 2. Definición del MDP (idéntica a RL I salvo el espacio de acciones)
# ---------------------------------------------------------------------------
DT = 0.01               # paso de control: 100 Hz
SUBPASOS = 10           # la física se integra en pasos de 1 ms
DURACION = 5.0          # s por episodio → 500 pasos
THETA_CAIDA = np.radians(10.0)      # más inclinado que esto = robot caído
THETA0_MAX = np.radians(3.06)       # error de colocación a mano medido (Test 10)
THETA_DOT0_MAX = 0.15               # rad/s, ídem

# Retardo del actuador, en pasos de control de 10 ms (lectura IMU + filtro + PWM).
# NO medido en el robot: es un supuesto de diseño para la randomización de dominio.
RETARDO_RANGO = (0, 2)

# Acción discreta (la de RL I): 9 niveles de duty, todos los no nulos sobre la zona muerta nominal.
NIVELES_DUTY = np.array([-121, -105, -90, -75, 0, 75, 90, 105, 121], dtype=np.float64)


class RobotBalanceadorEnv(gym.Env):
    """
    Estado observado (normalizado):  [θ/θ_caída,  θ̇/(ω₀·θ_caída),  u_anterior/CAP]
    Acción:      continua a ∈ [−1, 1] → duty u = 121·a      (accion="continua")
                 o índice 0..8 de NIVELES_DUTY             (accion="discreta", como RL I)
    Recompensa:  1 − (θ/θ_caída)² − 0.05·(u/CAP)² − 0.05·(Δu/2CAP)²   por paso; 0 si cae
    Fin:         terminated si |θ| > 10°;  truncated a los 5 s

    aleatorizar=True sortea en cada reset factor ~ U(1.0, 1.6), ω₀ ~ U(7.9, 8.1) y un
    retardo del actuador de 0, 1 o 2 pasos (0–20 ms).
    factor= / omega0= / retardo= fijan la planta (para evaluar robustez).
    """

    metadata = {"render_modes": []}

    def __init__(self, accion="continua", aleatorizar=False, factor=FACTOR_DRIVER, omega0=OMEGA0,
                 retardo=0, peso_u=0.05, peso_du=0.05):
        super().__init__()
        assert accion in ("continua", "discreta")
        self.accion, self.aleatorizar = accion, aleatorizar
        self.factor_fijo, self.omega0_fijo, self.retardo_fijo = factor, omega0, retardo
        self.peso_u, self.peso_du = peso_u, peso_du
        self.p = planta(factor, omega0)
        self.max_pasos = int(round(DURACION / DT))
        if accion == "continua":
            self.action_space = spaces.Box(-1.0, 1.0, shape=(1,), dtype=np.float32)
        else:
            self.action_space = spaces.Discrete(len(NIVELES_DUTY))
        self.observation_space = spaces.Box(-10.0, 10.0, shape=(3,), dtype=np.float32)

    # -- física ------------------------------------------------------------
    def torque_disponible(self, u_abs):
        """Fracción de K_U según cuántos motores superaron su zona muerta."""
        if u_abs < self.p["zm1"]:
            return 0.0
        if u_abs < self.p["zm2"]:
            return PROP_M1
        return 1.0

    def _integrar(self, u):
        aceleracion_motor = self.p["k_u"] * self.torque_disponible(abs(u)) * u
        w2 = self.p["omega0"] ** 2
        dt = DT / SUBPASOS
        for _ in range(SUBPASOS):                     # Euler semi-implícito
            theta_ddot = w2 * self.theta + aceleracion_motor
            self.theta_dot += theta_ddot * dt
            self.theta += self.theta_dot * dt

    def es_recuperable(self, theta, theta_dot):
        """El modo inestable del péndulo es x = θ + θ̇/ω₀. Con el torque máximo
        solo se puede frenar si |x| < θ_umbral (cota optimista: ignora la zona muerta)."""
        return abs(theta + theta_dot / self.p["omega0"]) < self.p["theta_umbral"]

    def duty(self, accion):
        """Acción del agente → duty de PWM."""
        if self.accion == "discreta":
            return float(NIVELES_DUTY[int(accion)])
        return float(CAP * np.clip(np.asarray(accion, dtype=np.float64).reshape(-1)[0], -1.0, 1.0))

    # -- interfaz Gymnasium -------------------------------------------------
    def _obs(self):
        return np.clip(np.array([self.theta / THETA_CAIDA,
                                 self.theta_dot / (OMEGA0 * THETA_CAIDA),
                                 self.u_anterior / CAP], dtype=np.float32), -10, 10)

    def reset(self, *, seed=None, options=None):
        super().reset(seed=seed)
        options = options or {}
        if self.aleatorizar:                          # randomización de dominio
            self.p = planta(self.np_random.uniform(*FACTOR_RANGO),
                            self.np_random.uniform(OMEGA0 - OMEGA0_INCERT, OMEGA0 + OMEGA0_INCERT))
            self.retardo = int(self.np_random.integers(RETARDO_RANGO[0], RETARDO_RANGO[1] + 1))
        else:
            self.p = planta(self.factor_fijo, self.omega0_fijo)
            self.retardo = self.retardo_fijo
        self.cola = [0.0] * self.retardo              # duties ya ordenados que todavía no llegaron al motor
        if "theta0" in options:                       # condición inicial fija (para graficar)
            self.theta = float(options["theta0"])
            self.theta_dot = float(options.get("theta_dot0", 0.0))
        else:                                         # sorteo: como colocarlo a mano
            for _ in range(10_000):
                self.theta = self.np_random.uniform(-THETA0_MAX, THETA0_MAX)
                self.theta_dot = self.np_random.uniform(-THETA_DOT0_MAX, THETA_DOT0_MAX)
                if self.es_recuperable(self.theta, self.theta_dot):
                    break
        self.paso, self.u_anterior = 0, 0.0
        return self._obs(), {"factor": self.p["factor"]}

    def step(self, accion):
        self.cola.append(self.duty(accion))
        u = self.cola.pop(0)                          # con retardo d, se aplica la orden de hace d pasos
        self._integrar(u)
        self.paso += 1

        recompensa = (1.0
                      - (self.theta / THETA_CAIDA) ** 2                       # estar vertical
                      - self.peso_u * (u / CAP) ** 2                          # gastar poca energía
                      - self.peso_du * ((u - self.u_anterior) / (2 * CAP)) ** 2)  # no "vibrar"
        self.u_anterior = u

        terminated = bool(abs(self.theta) > THETA_CAIDA)
        if terminated:
            recompensa = 0.0
        truncated = self.paso >= self.max_pasos
        info = {"theta": self.theta, "theta_dot": self.theta_dot, "u": u, "factor": self.p["factor"],
                "retardo": self.retardo}
        return self._obs(), float(recompensa), terminated, truncated, info
