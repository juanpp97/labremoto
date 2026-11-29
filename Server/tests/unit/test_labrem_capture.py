"""LabRem.py real: callbacks MQTT y captura del experimento.

Los mensajes son los del prototipo (2026-11-26). No se conecta a ningún broker: los
callbacks se llaman directamente y `client.publish` se reemplaza por un registro.
"""
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("paho.mqtt.client")
pytest.importorskip("parse")
pytest.importorskip("scipy")
pytest.importorskip("matplotlib")

SERVER = Path(__file__).resolve().parents[2]

# Al reiniciar (com4) sin experimento: el 4.º sensor no se disparó y llega desbordado.
TIEMPOS_AL_REINICIAR = b"955.62,466.21,370.03,18446742802399232.00"
TIEMPOS_EXPERIMENTO = b"171.21,519.39,297.43,236.85"


@pytest.fixture
def lr(monkeypatch):
    """Una instancia nueva del módulo por test (sus globales no se comparten)."""
    monkeypatch.syspath_prepend(str(SERVER))
    spec = importlib.util.spec_from_file_location("labrem_bajo_prueba", SERVER / "LabRem.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.publicados = []
    monkeypatch.setattr(module.client, "publish", lambda topic, msg: module.publicados.append(msg))
    return module


def msg(topic, payload):
    return SimpleNamespace(topic=topic, payload=payload)


def tiempos(lr, payload):
    lr.tiempoRecibidoBase(None, None, msg(lr.topic_tiempo_cin, payload))


def muestras(lr, indices=range(200)):
    for k in indices:
        payload = f"{k},{10.0 * k},{114.5},{-980.0}".encode()  # índice, t (ms), ax (mg), az (mg)
        lr.datoRecibidoMovil(None, None, msg(lr.topic_tiempo_cin_movil, payload))


def estado(lr):
    return lr.resultadosExperimento()["estado"]


def com8(lr):
    return lr.publicados.count("com8")


# ---------------------------------------------------------------- fuera de /iniciar
def test_no_experiment_yet_is_invalid(lr):
    assert estado(lr) == "invalidos"


def test_barrier_times_outside_an_experiment_are_discarded(lr):
    tiempos(lr, TIEMPOS_AL_REINICIAR)  # antes: mataba el hilo de MQTT
    tiempos(lr, TIEMPOS_EXPERIMENTO)
    assert estado(lr) == "invalidos"


def test_accelerometer_samples_outside_an_experiment_are_ignored(lr):
    muestras(lr)
    lr.prepararExperimento()
    lr.avanzarExperimento("Reiniciando Exp")
    assert com8(lr) == 1  # las muestras de antes no cuentan


# ---------------------------------------------------------------- durante /iniciar
def test_overflowed_barrier_time_marks_the_experiment_invalid(lr):
    lr.prepararExperimento()
    tiempos(lr, TIEMPOS_AL_REINICIAR)
    r = lr.resultadosExperimento()
    assert r["estado"] == "invalidos" and "sensor" in r["motivo"]


def test_full_accelerometer_and_times_compute_immediately(lr):
    lr.prepararExperimento()
    muestras(lr)
    assert estado(lr) == "pendientes"
    tiempos(lr, TIEMPOS_EXPERIMENTO)
    lr.avanzarExperimento("Reiniciando Exp")  # la rampa todavía vuelve
    assert lr.resultadosExperimento() == {"estado": "listos", "motivo": None, "fuente": "acelerometro"}
    assert com8(lr) == 0


def test_missing_samples_are_requested_with_com8_while_the_ramp_returns(lr, monkeypatch):
    monkeypatch.setattr(lr, "INTERVALO_PEDIDO_MOVIL_S", 0.0)
    lr.prepararExperimento()
    muestras(lr, range(150))
    lr.avanzarExperimento(None)  # todavía en el experimento: no se pide nada
    assert com8(lr) == 0
    lr.avanzarExperimento("Reiniciando Exp")
    assert com8(lr) == 1
    muestras(lr, range(200))  # el móvil reenvía todo (los índices repetidos no se cuentan dos veces)
    tiempos(lr, TIEMPOS_EXPERIMENTO)
    lr.avanzarExperimento("Reiniciando Exp")
    assert lr.resultadosExperimento()["fuente"] == "acelerometro"


def test_without_the_mobile_it_falls_back_to_barriers_after_the_requests(lr, monkeypatch):
    monkeypatch.setattr(lr, "INTERVALO_PEDIDO_MOVIL_S", 0.0)
    lr.prepararExperimento()
    for _ in range(5):
        lr.avanzarExperimento("Reiniciando Exp")
    assert com8(lr) == lr.MAX_PEDIDOS_MOVIL
    tiempos(lr, TIEMPOS_EXPERIMENTO)
    lr.avanzarExperimento("Exp Reiniciado")
    assert lr.resultadosExperimento()["fuente"] == "barreras"


def test_finalize_without_times_is_invalid(lr):
    lr.prepararExperimento()
    lr.finalizarExperimento(espera_max=0)
    r = lr.resultadosExperimento()
    assert r["estado"] == "invalidos" and "tiempos" in r["motivo"]


def test_finalize_with_times_but_incomplete_mobile_uses_barriers(lr):
    lr.prepararExperimento()
    muestras(lr, range(80))
    tiempos(lr, TIEMPOS_EXPERIMENTO)
    lr.finalizarExperimento(espera_max=0)
    assert lr.resultadosExperimento()["fuente"] == "barreras"
    tiempos(lr, TIEMPOS_AL_REINICIAR)  # ya cerrado: se descarta
    assert estado(lr) == "listos"


def test_a_new_experiment_discards_the_previous_result(lr):
    lr.prepararExperimento()
    tiempos(lr, TIEMPOS_EXPERIMENTO)
    lr.finalizarExperimento(espera_max=0)
    assert estado(lr) == "listos"
    lr.prepararExperimento()
    assert estado(lr) == "pendientes"
    with pytest.raises(RuntimeError):
        b"".join(lr.GraficarDatos())


def test_graphs_render_the_last_valid_result(lr):
    lr.Ang = 6.0
    lr.prepararExperimento()
    tiempos(lr, TIEMPOS_EXPERIMENTO)
    lr.finalizarExperimento(espera_max=0)
    for graficar in (lr.GraficarDatos, lr.GraficarDatos_accel, lr.GraficarDatos_vel, lr.GraficarDatos_esp):
        assert b"".join(graficar()).startswith(b"\x89PNG")
    assert lr.calculoExperimento().promedio == pytest.approx(1.126, abs=0.001)


# ---------------------------------------------------------------- robustez
@pytest.mark.parametrize("payload", [b"no-es-un-dato", b"250,1,2,3", b"-1,1,2,3", b"3,nan,1,1", b"1,2,3"])
def test_bad_accelerometer_messages_are_logged_not_raised(lr, payload):
    lr.prepararExperimento()
    lr.datoRecibidoMovil(None, None, msg(lr.topic_tiempo_cin_movil, payload))


def test_callback_errors_are_logged_with_the_raw_message(lr, caplog):
    lr.infoRecibida(None, None, msg(lr.topic_info, b""))
    assert "baseInfo" in caplog.text


def test_state_messages_record_when_they_arrived(lr):
    assert lr.estado_ts is None
    lr.infoRecibida(None, None, msg(lr.topic_info, b"Posicionando base"))
    assert lr.estado_base == "Posicionando base"
    assert lr.estado_ts is not None


@pytest.mark.parametrize("angulo", ["10.5", "15", "-1"])
def test_angles_outside_0_to_10_are_invalid(lr, angulo):
    with pytest.raises(lr.AnguloInvalidoError):
        lr.validarAngulo(angulo)


def test_mqtt_is_not_connected_before_conectar(lr):
    assert lr.mqttConectado() is False
