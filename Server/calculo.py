"""Cálculo de los resultados del experimento y sus gráficos.

Funciones puras (sin MQTT ni estado global): reciben las mediciones y devuelven un
resultado inmutable; los gráficos se dibujan a partir de ese resultado.

El algoritmo es el del servidor que corría en la Raspberry hasta 2026-11 (copia en
`legacy/`), validado contra sus gráficos:
  - Barreras: spline cúbico de la posición con velocidad inicial cero, derivada numérica
    y recta de mínimos cuadrados para la velocidad (aceleración constante).
  - Acelerómetro: velocidad y posición integradas con la aceleración promedio.
Correcciones respecto de esa versión: el gráfico de sensores usa los tiempos acumulados
(antes dibujaba los parciales), la aceleración teórica vale 0 con la rampa a 0° (antes
fallaba) y el eje de distancia está en metros (decía cm).
"""
import math
from dataclasses import dataclass
from io import BytesIO
from typing import Optional, Sequence

import numpy as np
from matplotlib.backends.backend_agg import FigureCanvasAgg as FigureCanvas
from matplotlib.figure import Figure
from scipy.interpolate import CubicSpline

# Posición de los sensores de barrera respecto del origen, en metros.
DISTANCIA = (0.0, 0.02, 0.30, 0.60, 0.90)
N_SAMPLES = 200  # muestras del acelerómetro por experimento (100 Hz)
G = 9.81

MAX_TIEMPO_PARCIAL_MS = 10000.0  # el recorrido entero dura ~1-2 s
RECORTE_FINAL_MS = 50.0  # se descarta el final (frenado contra el tope)
MAX_DURACION_MS = 3000.0
MIN_DURACION_MS = 100.0


@dataclass(frozen=True)
class MuestrasMovil:
    """Las 200 muestras del acelerómetro: tiempo (ms) y aceleración en x (g)."""

    t_ms: Sequence[float]
    ax_g: Sequence[float]


@dataclass(frozen=True)
class Resultado:
    fuente: str  # "acelerometro" | "barreras"
    angulo: float
    teorica: float  # g·sen(θ), m/s²
    promedio: float  # aceleración promedio medida, m/s²
    sensores_t_ms: tuple  # tiempos acumulados de paso por cada sensor (incluye el 0)
    interp_t_ms: np.ndarray  # spline de la posición, para el gráfico de sensores
    interp_x_m: np.ndarray
    t_ms: np.ndarray  # eje de tiempo de las series
    x_m: np.ndarray
    v_ms: np.ndarray
    a_ms2: np.ndarray


def validar_tiempos(parciales: Sequence[float]) -> Optional[str]:
    """None si los 4 tiempos parciales (ms) son utilizables; si no, el motivo.

    Un sensor que no se disparó llega como un valor desbordado (p. ej. 1.8e16).
    """
    if len(parciales) != 4:
        return "Se esperaban 4 tiempos de barrera."
    for t in parciales:
        if not math.isfinite(t) or t <= 0 or t > MAX_TIEMPO_PARCIAL_MS:
            return "Algún sensor de barrera no registró el paso del móvil."
    if sum(parciales) - RECORTE_FINAL_MS < MIN_DURACION_MS:
        return "Los tiempos de barrera son demasiado cortos."
    return None


def calcular(parciales: Sequence[float], angulo: float, movil: Optional[MuestrasMovil] = None) -> Resultado:
    """Resultado del experimento. Usa el acelerómetro si hay muestras; si no, las barreras.

    `parciales` debe pasar validar_tiempos().
    """
    tiempo_c = [0.0, *map(float, parciales)]
    t_max = min(sum(tiempo_c) - RECORTE_FINAL_MS, MAX_DURACION_MS)
    acumulados = np.cumsum(tiempo_c)
    t_m = np.linspace(0, t_max, int(t_max / 10) + 1)
    spline = CubicSpline(acumulados, DISTANCIA, bc_type=((1, 0.0), (2, 0.0)))
    esp_int = spline(t_m)
    teorica = math.sin(math.radians(angulo)) * G if angulo else 0.0
    comunes = dict(
        angulo=float(angulo),
        teorica=teorica,
        sensores_t_ms=tuple(float(x) for x in acumulados),
        interp_t_ms=t_m,
        interp_x_m=esp_int,
    )

    if movil is not None:
        t_mov = np.asarray(movil.t_ms, dtype=float)
        acel = np.asarray(movil.ax_g, dtype=float) * G
        aprom = float(np.average(acel))
        vel = np.zeros(t_mov.size)
        esp = np.zeros(t_mov.size)
        for k in range(1, t_mov.size):
            dt = (t_mov[k] - t_mov[k - 1]) * 0.001
            vel[k] = vel[k - 1] + aprom * dt
            esp[k] = esp[k - 1] + 0.5 * (vel[k - 1] + vel[k]) * dt
        fin = t_mov.size - 1  # como el original: se grafican las primeras 199 muestras
        return Resultado(
            fuente="acelerometro",
            promedio=float(np.average(acel[:fin])),
            t_ms=t_mov[: fin + 1],
            x_m=esp[:fin],
            v_ms=vel[:fin],
            a_ms2=acel[:fin],
            **comunes,
        )

    muestras = t_m.size - 1
    vel = np.zeros(muestras)
    acel = np.zeros(muestras)
    for k in range(1, muestras):
        dt = (t_m[k] - t_m[k - 1]) * 0.001
        vel[k] = (esp_int[k] - esp_int[k - 1]) / dt
        acel[k] = (vel[k] - vel[k - 1]) / dt
    acel[0:2] = acel[3]
    # Velocidad: recta de mínimos cuadrados (aceleración constante).
    t_lsq = t_m[1:] * 0.001
    a = np.vstack((t_lsq, np.ones(t_lsq.size))).T
    pendiente, ordenada = np.linalg.lstsq(a, vel, rcond=None)[0]
    vel_fit = pendiente * t_lsq + ordenada
    return Resultado(
        fuente="barreras",
        promedio=float(np.average(acel[:muestras])),
        t_ms=t_m,
        x_m=esp_int[:muestras],
        v_ms=vel_fit[:muestras],
        a_ms2=acel,
        **comunes,
    )


# ------------------------------------------------------------------ gráficos
def _png(fig) -> bytes:
    output = BytesIO()
    FigureCanvas(fig).print_png(output)
    return output.getvalue()


def grafico_sensores(r: Resultado) -> bytes:
    fig = Figure()
    axis = fig.add_subplot(1, 1, 1)
    axis.set_title("Sensores de barrera")
    axis.set_xlabel("Tiempo (ms)")
    axis.set_ylabel("Distancia (m)")
    axis.plot(r.sensores_t_ms, DISTANCIA, "ro", label="Sensores")
    axis.plot(r.interp_t_ms, r.interp_x_m, label="Interpolación")
    axis.legend()
    return _png(fig)


def grafico_aceleracion(r: Resultado) -> bytes:
    fig = Figure()
    axis = fig.add_subplot(1, 1, 1)
    axis.set_title("Aceleracion")
    axis.set_xlabel("Tiempo (ms)")
    axis.set_ylabel("Aceleracion (m/s^2)")
    extremos = [r.t_ms[0], r.t_ms[len(r.a_ms2)]]
    axis.plot(extremos, [r.teorica, r.teorica])
    axis.plot(extremos, [r.promedio, r.promedio])
    axis.legend(["Teorico", "Promedio"])
    axis.set_ylim(0, 3)
    return _png(fig)


def grafico_velocidad(r: Resultado) -> bytes:
    fig = Figure()
    axis = fig.add_subplot(1, 1, 1)
    axis.set_title("Velocidad")
    axis.set_xlabel("Tiempo (ms)")
    axis.set_ylabel("Velocidad(m/s)")
    axis.plot(r.t_ms[: len(r.v_ms)], r.v_ms)
    return _png(fig)


def grafico_espacio(r: Resultado) -> bytes:
    fig = Figure()
    axis = fig.add_subplot(1, 1, 1)
    axis.set_title("Espacio Recorrido")
    axis.set_xlabel("Tiempo (ms)")
    axis.set_ylabel("Espacio (m)")
    axis.plot(r.t_ms[: len(r.x_m)], r.x_m)
    return _png(fig)
