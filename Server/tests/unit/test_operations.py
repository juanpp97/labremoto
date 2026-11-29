"""Estimación de avance de hardware/operations.py (sin hilos: _describe es puro)."""
import pytest

from hardware.operations import (
    COMPLETADA, EN_CURSO, PROGRESS_CAP, TIMEOUT, OperationRunner, _describe, _Op,
)
from tests.fakes import RoutesLabRem


@pytest.fixture
def runner():
    return OperationRunner(RoutesLabRem(), segundos_por_grado=2.0, margen_s=3.0, experimento_s=6.0)


def started(plan, inicio=100.0):
    op = _Op(plan=plan, epoch=1)
    op.inicio = inicio
    return op


def test_plan_inclinar_estimate_and_limit(runner):
    p = runner.plan_inclinar(1, 10.0)
    assert (p.desde, p.hasta, p.movimiento_s, p.estimado_s) == (0.0, 10.0, 20.0, 23.0)
    assert p.limite_s == 23.0 * 1.5 + 10.0


def test_plan_iniciar_includes_experiment_before_ramp_moves(runner):
    runner._angulo, runner._angulo_epoch = 8.0, 1
    p = runner.plan_iniciar(1)
    assert (p.desde, p.hasta, p.espera_s, p.estimado_s) == (8.0, 0.0, 6.0, 3.0 + 6.0 + 16.0)


def test_unknown_angle_plans_for_the_worst_case(runner):
    runner._angulo, runner._angulo_epoch = None, 1
    p = runner.plan_reiniciar(1)
    assert p.desde is None
    assert p.movimiento_s == 2.0 * 10  # peor caso: el ángulo máximo


def test_retilt_goes_through_zero(runner):
    # 8° → 5°: el firmware baja a 0° y sube a 5°, son 13° de recorrido, no 3°.
    runner._angulo, runner._angulo_epoch = 8.0, 1
    p = runner.plan_inclinar(1, 5.0)
    assert p.pasa_por_cero and p.movimiento_s == 2.0 * 13
    op = started(p)
    assert _describe(op, now=110.0, angulo_actual=None)["angulo_estimado"] == 3.0  # bajando (5° recorridos)
    assert _describe(op, now=122.0, angulo_actual=None)["angulo_estimado"] == 3.0  # subiendo (11° recorridos)
    assert "primero vuelve a 0°" in _describe(op, now=101.0, angulo_actual=None)["etapa"]


def test_retilt_with_unknown_angle_plans_for_the_worst_case(runner):
    runner._angulo, runner._angulo_epoch = None, 1
    assert runner.plan_inclinar(1, 5.0).movimiento_s == 2.0 * (10 + 5)


def test_tilt_from_zero_goes_straight(runner):
    p = runner.plan_inclinar(1, 5.0)
    assert not p.pasa_por_cero
    assert _describe(started(p), now=101.0, angulo_actual=None)["etapa"] == "Inclinando a 5°"


def test_other_epoch_starts_from_zero(runner):
    runner._angulo, runner._angulo_epoch = 12.0, 1
    assert runner.plan_inclinar(2, 5.0).desde == 0.0


def test_progress_and_angle_midway(runner):
    op = started(runner.plan_inclinar(1, 10.0))
    d = _describe(op, now=110.0, angulo_actual=None)
    assert d["progreso"] == round(10 / 23, 3)
    assert d["angulo_estimado"] == 5.0  # 10 s de 20 s de movimiento
    assert d["restante_s"] == 13.0
    assert d["demorado"] is False


def test_progress_is_capped_until_the_base_confirms(runner):
    op = started(runner.plan_inclinar(1, 10.0))
    d = _describe(op, now=160.0, angulo_actual=None)
    assert d["progreso"] == PROGRESS_CAP
    assert d["angulo_estimado"] == round(10.0 * PROGRESS_CAP, 1)
    assert d["restante_s"] == 0.0
    assert d["demorado"] is True


def test_completed_operation_is_full(runner):
    op = started(runner.plan_inclinar(1, 10.0))
    op.resultado, op.fin = COMPLETADA, 115.0
    d = _describe(op, now=500.0, angulo_actual=10.0)
    assert (d["progreso"], d["angulo_estimado"], d["transcurrido_s"]) == (1.0, 10.0, 15.0)


def test_iniciar_angle_holds_during_the_experiment(runner):
    runner._angulo, runner._angulo_epoch = 8.0, 1
    op = started(runner.plan_iniciar(1))
    assert _describe(op, now=104.0, angulo_actual=None)["angulo_estimado"] == 8.0
    assert _describe(op, now=114.0, angulo_actual=None)["angulo_estimado"] == 4.0


def test_timeout_reports_unknown_angle(runner):
    op = started(runner.plan_inclinar(1, 10.0))
    op.resultado, op.fin = TIMEOUT, 150.0
    d = _describe(op, now=150.0, angulo_actual=None)
    assert d["angulo_estimado"] is None
    assert d["demorado"] is False
    assert d["resultado"] != EN_CURSO


def test_waiting_for_hardware_has_no_progress(runner):
    op = _Op(plan=runner.plan_inclinar(1, 6.0), epoch=1)
    d = _describe(op, now=0.0, angulo_actual=None)
    assert (d["progreso"], d["angulo_estimado"], d["transcurrido_s"]) == (0.0, 0.0, 0.0)
