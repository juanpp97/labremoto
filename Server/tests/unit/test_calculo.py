"""calculo.py: resultados del experimento, validados contra el servidor anterior.

Experimento capturado en el prototipo el 2026-11-26 a 6°: tiempos parciales
171.21, 519.39, 297.43, 236.85 ms, sin datos del acelerómetro. El servidor anterior
graficó para ese experimento: aceleración promedio ~1,13 m/s², velocidad final
~1,37 m/s y espacio final ~0,82 m, hasta t ~1175 ms.
"""
import math

import numpy as np
import pytest

pytest.importorskip("scipy")
pytest.importorskip("matplotlib")

import calculo  # noqa: E402

TIEMPOS = [171.21, 519.39, 297.43, 236.85]


def es_png(data):
    return data.startswith(b"\x89PNG")


def test_barrier_result_matches_the_previous_server():
    r = calculo.calcular(TIEMPOS, angulo=6.0)
    assert r.fuente == "barreras"
    assert r.promedio == pytest.approx(1.126, abs=0.001)
    assert r.v_ms[-1] == pytest.approx(1.369, abs=0.001)
    assert r.x_m[-1] == pytest.approx(0.821, abs=0.001)
    assert r.t_ms[-1] == pytest.approx(1174.88)
    assert r.teorica == pytest.approx(9.81 * math.sin(math.radians(6)))


def test_barrier_velocity_is_a_straight_line_starting_near_zero():
    r = calculo.calcular(TIEMPOS, angulo=6.0)
    pendientes = np.diff(r.v_ms) / np.diff(r.t_ms[: len(r.v_ms)] * 0.001)
    assert np.allclose(pendientes, pendientes[0])  # aceleración constante
    assert abs(r.v_ms[0]) < 0.05


def test_sensor_times_are_cumulative():
    r = calculo.calcular(TIEMPOS, angulo=6.0)
    assert r.sensores_t_ms == pytest.approx((0.0, 171.21, 690.60, 988.03, 1224.88))


def test_accelerometer_result_uses_the_average_acceleration():
    t = [10.0 * k for k in range(200)]
    ax = [0.1145] * 200  # g
    r = calculo.calcular(TIEMPOS, angulo=6.0, movil=calculo.MuestrasMovil(t_ms=t, ax_g=ax))
    a = 0.1145 * 9.81
    assert r.fuente == "acelerometro"
    assert r.promedio == pytest.approx(a)
    assert len(r.v_ms) == len(r.x_m) == len(r.a_ms2) == 199
    # v = a·t y x = a·t²/2, con t en segundos
    assert r.v_ms[-1] == pytest.approx(a * 1.98)
    assert r.x_m[-1] == pytest.approx(a * 1.98**2 / 2, rel=1e-3)


def test_zero_angle_has_zero_theoretical_acceleration():
    r = calculo.calcular(TIEMPOS, angulo=0.0)
    assert r.teorica == 0.0
    assert es_png(calculo.grafico_aceleracion(r))  # antes fallaba con 0°


@pytest.mark.parametrize("movil", [None, calculo.MuestrasMovil(t_ms=[10.0 * k for k in range(200)], ax_g=[0.1] * 200)])
def test_all_graphs_render(movil):
    r = calculo.calcular(TIEMPOS, angulo=6.0, movil=movil)
    for grafico in (calculo.grafico_sensores, calculo.grafico_aceleracion,
                    calculo.grafico_velocidad, calculo.grafico_espacio):
        assert es_png(grafico(r))


@pytest.mark.parametrize(
    "tiempos",
    [
        [955.62, 466.21, 370.03, 18446742802399232.00],  # 4.º sensor no disparado (captura real)
        [0.0, 10.0, 10.0, 10.0],
        [-5.0, 10.0, 10.0, 10.0],
        [float("nan"), 1.0, 1.0, 1.0],
        [1.0, 2.0, 3.0],
        [20.0, 20.0, 20.0, 20.0],  # demasiado corto: < 100 ms útiles
    ],
)
def test_invalid_barrier_times_are_rejected(tiempos):
    assert calculo.validar_tiempos(tiempos) is not None


def test_valid_barrier_times_pass():
    assert calculo.validar_tiempos(TIEMPOS) is None
