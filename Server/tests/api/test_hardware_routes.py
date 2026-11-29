import threading
import time

import pytest

from hardware.operations import STATE_HOMED
from lease.models import LeaseState
from tests.appkit import build_app, lease_headers, wait_until
from tests.fakes import FakeReader

ENDPOINTS = [
    ("post", "/inclinar"),
    ("get", "/iniciar"),
    ("get", "/reiniciar"),
    ("get", "/grafica-sensores"),
    ("get", "/resultados/grafica-aceleracion"),
    ("get", "/resultados/grafica-velocidad"),
    ("get", "/resultados/grafica-espacio"),
    ("get", "/estado-base"),
]


@pytest.fixture
def built():
    envs = []

    def factory(**kw):
        env = build_app(**kw)
        envs.append(env)
        return env

    yield factory
    for env in envs:
        if env.lr.gate is not None:
            env.lr.gate.set()
        env.manager.stop()


@pytest.fixture
def env(built):
    return built()


def call(env, method, path, grant=None, **kw):
    headers = lease_headers(grant) if grant else {}
    return getattr(env.client, method)(path, headers=headers, **kw)


# ------------------------------------------------------------- auth / lease
@pytest.mark.parametrize("method,path", ENDPOINTS)
def test_every_hardware_endpoint_requires_a_lease(env, method, path):
    r = call(env, method, path)
    assert r.status_code == 401
    assert r.get_json() == {"error": "lease_invalid", "reason": "unknown"}
    assert env.lr.calls == []


@pytest.mark.parametrize("method,path", ENDPOINTS)
def test_every_hardware_endpoint_rejects_a_released_lease(env, method, path):
    grant = env.acquire()
    env.client.post("/resource/release", headers=lease_headers(grant))
    r = call(env, method, path, grant)
    assert r.status_code == 401
    assert r.get_json() == {"error": "lease_invalid", "reason": "released"}
    assert env.lr.calls == []


def test_jwt_alone_is_not_enough_for_hardware(env):
    r = env.client.post("/inclinar", headers=env.jwt("alice"), data={"angulo": "5"})
    assert r.status_code == 401
    assert env.lr.calls == []


# --------------------------------------------------- comandos asincrónicos
def estado(env, grant):
    r = call(env, "get", "/estado-base", grant)
    assert r.status_code == 200
    return r.get_json()


def wait_result(env, grant, timeout=3.0):
    assert wait_until(lambda: estado(env, grant)["resultado"] != "en_curso", timeout)
    return estado(env, grant)


def test_inclinar_responds_202_and_server_tracks_until_base_lista(env):
    grant = env.acquire()
    r = call(env, "post", "/inclinar", grant, data={"angulo": "10"})
    assert r.status_code == 202
    body = r.get_json()
    assert body["operacion"] == "inclinar"
    assert (body["desde"], body["hasta"]) == (0.0, 10.0)
    final = wait_result(env, grant)
    assert final["resultado"] == "completada"
    assert final["fase"] == "Base lista"
    assert (final["progreso"], final["angulo_estimado"], final["restante_s"]) == (1.0, 10.0, 0.0)
    assert env.lr.calls == ["ang 10.0"]


@pytest.mark.parametrize("value", ["20", "-1", "abc"])
def test_inclinar_invalid_angle_is_400_e02(env, value):
    grant = env.acquire()
    r = call(env, "post", "/inclinar", grant, data={"angulo": value})
    assert r.status_code == 400
    assert r.get_json()["code"] == "E02"
    assert isinstance(r.get_json()["msg"], str)
    assert env.lr.calls == []


@pytest.mark.parametrize(
    "method,path", [("post", "/inclinar"), ("get", "/iniciar"), ("get", "/reiniciar")]
)
def test_command_with_base_not_ready_is_400_e01(env, method, path):
    env.lr.estado_base = "Iniciando Exp..."
    grant = env.acquire()
    r = call(env, method, path, grant, data={"angulo": "5"})
    assert r.status_code == 400
    assert r.get_json() == {"msg": "La base no está lista", "code": "E01"}
    assert env.lr.calls == []
    assert estado(env, grant)["operacion"] is None  # el intento fallido no deja rastro


@pytest.mark.parametrize("path,command", [("/iniciar", "com1"), ("/reiniciar", "com4")])
def test_iniciar_and_reiniciar_track_until_ramp_is_back_at_zero(env, path, command):
    grant = env.acquire()
    call(env, "post", "/inclinar", grant, data={"angulo": "8"})
    wait_result(env, grant)
    r = call(env, "get", path, grant)
    assert r.status_code == 202
    assert (r.get_json()["desde"], r.get_json()["hasta"]) == (8.0, 0.0)
    final = wait_result(env, grant)
    assert (final["operacion"], final["resultado"]) == (path[1:], "completada")
    assert final["fase"] == "Exp Reiniciado"
    assert final["angulo_estimado"] == 0.0
    assert env.lr.calls == ["ang 8.0", command]


def test_commands_and_graphs_are_409_while_an_operation_is_running(env):
    env.lr.gate = threading.Event()  # la base queda "en movimiento"
    grant = env.acquire()
    assert call(env, "post", "/inclinar", grant, data={"angulo": "5"}).status_code == 202
    for method, path in [("post", "/inclinar"), ("get", "/iniciar"), ("get", "/reiniciar")]:
        r = call(env, method, path, grant, data={"angulo": "3"})
        assert (r.status_code, r.get_json()["code"]) == (409, "E04"), path
    # Los gráficos no tocan el hardware: se sirven aunque la base se esté moviendo.
    assert call(env, "get", "/grafica-sensores", grant).status_code == 200
    assert estado(env, grant)["resultado"] == "en_curso"
    env.lr.gate.set()
    assert wait_result(env, grant)["resultado"] == "completada"
    assert env.lr.calls == ["ang 5.0"]


def test_estado_base_never_talks_to_the_base(env):
    grant = env.acquire()
    before = env.lr.com5
    for _ in range(5):
        body = estado(env, grant)
    assert body == {
        "operacion": None, "resultado": None, "fase": None, "fase_hace_s": None,
        "angulo_estimado": 0.0, "mensaje": None, "resultados": None,
    }
    assert env.lr.com5 == before


def test_estado_base_requires_a_lease(env):
    assert env.client.get("/estado-base").status_code == 401


def test_operation_times_out_when_the_base_never_confirms(built):
    env = built(operations_options={
        "segundos_por_grado": 0.0, "margen_s": 0.01, "margen_limite_s": 0.05,
        "confirmacion_min_s": 60.0,
    })
    env.lr.gate = threading.Event()  # el estado se queda en "Base lista" (respuesta vieja)
    grant = env.acquire()
    assert call(env, "post", "/inclinar", grant, data={"angulo": "5"}).status_code == 202
    final = wait_result(env, grant)
    assert final["resultado"] == "timeout"
    assert isinstance(final["mensaje"], str)
    assert final["angulo_estimado"] is None  # tras un timeout el ángulo es desconocido
    # Se puede volver a operar; sin ángulo conocido se planifica para el peor caso.
    env.lr.gate, env.lr.pending = None, []
    r = call(env, "get", "/reiniciar", grant)
    assert r.status_code == 202
    assert r.get_json()["desde"] is None


def test_stale_target_state_needs_min_time_before_confirming(built):
    env = built(operations_options={"confirmacion_min_s": 0.1})
    env.lr.estado_base = "Exp Reiniciado"
    env.lr.scripts["com4"] = []  # ya está en 0: el firmware no pasa por estados intermedios
    grant = env.acquire()
    t0 = time.monotonic()
    assert call(env, "get", "/reiniciar", grant).status_code == 202
    assert wait_result(env, grant)["resultado"] == "completada"
    assert time.monotonic() - t0 >= 0.1


def test_estimate_uses_seconds_per_degree_and_last_known_angle(built):
    env = built(operations_options={"segundos_por_grado": 2.0, "margen_s": 3.0})
    grant = env.acquire()
    body = call(env, "post", "/inclinar", grant, data={"angulo": "10"}).get_json()
    assert body["estimado_s"] == 23.0  # 3 s + 2 s/grado x 10 grados
    wait_result(env, grant)
    body = call(env, "post", "/inclinar", grant, data={"angulo": "4"}).get_json()
    # 10° → 4° pasa por 0°: 3 s + 2 s/grado x (10 + 4) grados
    assert (body["desde"], body["estimado_s"]) == (10.0, 31.0)


def test_new_lease_starts_from_zero_and_does_not_see_previous_operation(env):
    first = env.acquire("alice")
    call(env, "post", "/inclinar", first, data={"angulo": "9"})
    wait_result(env, first)
    env.client.post("/resource/release", headers=lease_headers(first))
    second = env.acquire("bob")
    assert estado(env, second)["operacion"] is None
    assert estado(env, second)["angulo_estimado"] == 0.0  # safe_state dejó la base en 0
    body = call(env, "post", "/inclinar", second, data={"angulo": "3"}).get_json()
    assert body["desde"] == 0.0


# ------------------------------------------------------------------ gráficos
@pytest.mark.parametrize(
    "path,tag",
    [
        ("/grafica-sensores", b"sensores"),
        ("/resultados/grafica-aceleracion", b"accel"),
        ("/resultados/grafica-velocidad", b"vel"),
        ("/resultados/grafica-espacio", b"esp"),
    ],
)
def test_graphs_return_materialized_png(env, path, tag):
    grant = env.acquire()
    r = call(env, "get", path, grant)
    assert r.status_code == 200
    assert r.mimetype == "image/png"
    assert r.data == b"PNG-fake-" + tag


# ---------------------------------------------------------- fencing por HTTP
def test_lease_end_waits_for_the_base_then_safe_state_runs(built):
    env = built(async_reset=True)
    env.lr.gate = threading.Event()  # la base queda "en movimiento"
    grant = env.acquire()
    assert call(env, "get", "/iniciar", grant).status_code == 202
    assert env.ops.busy()

    r = env.client.post("/admin/resource/force-release", headers=env.jwt("admin"))
    assert r.status_code == 200  # responde sin esperar al hardware
    assert wait_until(lambda: env.manager.status().state is LeaseState.RESETTING)
    # Mientras la base se mueve, su estado no es confiable: el seguimiento continúa y
    # safe_state espera el io_lock.
    time.sleep(0.1)
    assert env.ops.busy()
    assert env.driver.safe_state_calls == 1  # solo el de arranque

    env.lr.gate.set()  # la base termina su movimiento
    assert wait_until(lambda: not env.ops.busy())
    assert env.ops._op.resultado == "completada"
    assert wait_until(lambda: env.manager.status().state is LeaseState.FREE)
    assert env.driver.safe_state_calls == 2

    r = call(env, "get", "/reiniciar", grant)
    assert r.status_code == 401
    assert r.get_json()["reason"] == "forced"
    assert env.lr.calls == ["com1"]  # el comando posterior jamás se ejecutó


def test_command_is_not_published_after_the_lease_ended(env):
    grant = env.acquire()
    env.client.post("/resource/release", headers=lease_headers(grant))
    assert call(env, "get", "/iniciar", grant).status_code == 401
    assert env.lr.calls == []


def test_publish_failure_does_not_leave_an_operation_running(env):
    grant = env.acquire()
    env.lr.publish_error = RuntimeError("broker caído")
    assert call(env, "get", "/iniciar", grant).status_code == 500
    assert not env.ops.busy()
    assert estado(env, grant)["operacion"] is None


# -------------------------------------------------------------------- cámara
def test_camera_requires_valid_stream_token(env):
    grant = env.acquire()
    assert env.client.get("/camera").status_code == 401
    assert env.client.get("/camera?t=nope").status_code == 401
    # el lease token NO sirve como ticket de cámara
    assert env.client.get(f"/camera?t={grant['lease_token']}").status_code == 401


def test_camera_streams_frames_with_proper_headers(built):
    readers = []

    def factory():
        readers.append(FakeReader())
        return readers[-1]

    env = built(reader_factory=factory)
    grant = env.acquire()
    r = env.client.get(f"/camera?t={grant['stream_token']}", buffered=False)
    assert r.status_code == 200
    assert r.mimetype == "multipart/x-mixed-replace"
    assert r.headers["Cache-Control"] == "no-store"
    assert r.headers["X-Accel-Buffering"] == "no"
    first = next(iter(r.response))
    assert first.startswith(b"--frame\r\nContent-Type: image/webp")
    r.close()


def test_camera_stops_when_lease_ends_and_closes_reader(built):
    readers = []

    def factory():
        readers.append(FakeReader())
        return readers[-1]

    env = built(reader_factory=factory)
    grant = env.acquire()
    r = env.client.get(f"/camera?t={grant['stream_token']}", buffered=False)
    stream = iter(r.response)
    next(stream)
    env.client.post("/resource/release", headers=lease_headers(grant))
    with pytest.raises(StopIteration):
        next(stream)
    assert wait_until(lambda: readers[0].closed)
    assert wait_until(lambda: not env.camera.is_running())


def test_camera_closes_reader_when_client_disconnects(built):
    readers = []

    def factory():
        readers.append(FakeReader())
        return readers[-1]

    env = built(reader_factory=factory)
    grant = env.acquire()
    r = env.client.get(f"/camera?t={grant['stream_token']}", buffered=False)
    next(iter(r.response))
    r.close()  # el cliente corta la conexión
    assert wait_until(lambda: readers[0].closed)
    assert env.camera.viewers == 0


def test_camera_stream_token_dies_with_the_lease(env):
    grant = env.acquire()
    env.client.post("/resource/release", headers=lease_headers(grant))
    assert env.client.get(f"/camera?t={grant['stream_token']}").status_code == 401


class BusyDevice:
    """Simula /dev/video0: abrirlo con otro reader abierto falla como en el hardware real."""

    def __init__(self):
        self.readers = []
        self.busy_errors = 0

    def __call__(self):
        if any(not r.closed for r in self.readers):
            self.busy_errors += 1
            raise OSError("Device or resource busy")
        self.readers.append(FakeReader())
        return self.readers[-1]


def _open_stream(env, grant):
    r = env.client.get(f"/camera?t={grant['stream_token']}", buffered=False)
    stream = iter(r.response)
    assert next(stream).startswith(b"--frame")
    return r, stream


def test_camera_two_streams_share_a_single_device(built):
    device = BusyDevice()
    env = built(reader_factory=device)
    grant = env.acquire()
    r1, s1 = _open_stream(env, grant)
    r2, s2 = _open_stream(env, grant)  # p. ej. recarga con el stream anterior abierto
    next(s1)
    next(s2)
    assert len(device.readers) == 1
    assert device.busy_errors == 0
    assert env.camera.viewers == 2
    r1.close()
    r2.close()
    assert wait_until(lambda: device.readers[0].closed)


def test_camera_reconnect_waits_for_the_device_to_be_released(built):
    device = BusyDevice()
    env = built(reader_factory=device)
    grant = env.acquire()
    for _ in range(5):  # salir y volver a entrar enseguida, varias veces
        r, _stream = _open_stream(env, grant)
        r.close()
    assert device.busy_errors == 0
    assert wait_until(lambda: all(rd.closed for rd in device.readers))


def test_camera_works_for_the_next_lease_after_release(built):
    device = BusyDevice()
    env = built(reader_factory=device)
    first = env.acquire("alice")
    r, stream = _open_stream(env, first)
    env.client.post("/resource/release", headers=lease_headers(first))
    with pytest.raises(StopIteration):
        next(stream)
    r.close()
    assert wait_until(lambda: env.manager.status().state is LeaseState.FREE)
    second = env.acquire("bob")
    r2, _ = _open_stream(env, second)  # recibe frames (reutiliza o reabre el dispositivo)
    r2.close()
    assert device.busy_errors == 0
    assert wait_until(lambda: all(rd.closed for rd in device.readers))


def test_camera_retries_when_the_device_fails_to_open(built):
    attempts = []

    def flaky():
        attempts.append(1)
        if len(attempts) == 1:
            raise OSError("Device or resource busy")
        return FakeReader()

    env = built(reader_factory=flaky)
    env.camera._retry_wait = 0.01
    grant = env.acquire()
    r, _ = _open_stream(env, grant)
    r.close()
    assert len(attempts) >= 2


# ------------------------------------------- robustez frente al prototipo real
def test_graphs_are_409_e05_without_valid_measurements(env):
    env.lr.resultado = {"estado": "invalidos", "motivo": "Algún sensor de barrera no registró el paso del móvil.", "fuente": None}
    grant = env.acquire()
    r = call(env, "get", "/grafica-sensores", grant)
    assert r.status_code == 409
    assert r.get_json() == {"msg": "Algún sensor de barrera no registró el paso del móvil.", "code": "E05"}


def test_iniciar_opens_and_closes_the_measurement_capture(env):
    grant = env.acquire()
    call(env, "post", "/inclinar", grant, data={"angulo": "5"})
    wait_result(env, grant)
    assert env.lr.experimentos == 0  # inclinar no abre la captura
    call(env, "get", "/iniciar", grant)
    assert env.lr.experimentos == 1
    wait_result(env, grant)
    assert env.lr.experimento_activo is False


def test_capture_is_closed_even_if_iniciar_times_out(built):
    env = built(operations_options={"segundos_por_grado": 0.0, "margen_s": 0.01, "margen_limite_s": 0.05,
                                    "experimento_s": 0.0})
    env.lr.gate = threading.Event()  # la base nunca termina
    grant = env.acquire()
    call(env, "get", "/iniciar", grant)
    assert wait_result(env, grant)["resultado"] == "timeout"
    assert env.lr.experimento_activo is False


def test_command_without_mqtt_is_503_e06(env):
    env.lr.mqtt_ok = False
    grant = env.acquire()
    r = call(env, "post", "/inclinar", grant, data={"angulo": "5"})
    assert (r.status_code, r.get_json()) == (503, {"msg": "Sin comunicación con la base", "code": "E06"})
    assert env.lr.calls == []


def test_losing_mqtt_during_an_operation_ends_it_as_error(env):
    env.lr.gate = threading.Event()
    grant = env.acquire()
    call(env, "post", "/inclinar", grant, data={"angulo": "5"})
    env.lr.mqtt_ok = False
    final = wait_result(env, grant)
    assert final["resultado"] == "error"
    assert "MQTT" in final["mensaje"]


def test_stale_target_state_is_never_taken_as_confirmation(built):
    env = built(operations_options={"confirmacion_min_s": 0.0})
    grant = env.acquire()
    env.lr.estado_ts = time.monotonic()  # "Base lista" llegó ANTES del comando
    env.lr.silent = True  # y la base no vuelve a responder
    call(env, "post", "/inclinar", grant, data={"angulo": "5"})
    time.sleep(0.05)
    body = estado(env, grant)
    assert body["resultado"] == "en_curso"  # el objetivo viejo no confirma
    assert body["fase"] == "Base lista" and body["fase_desde_comando"] is False
    env.lr.silent = False
    final = wait_result(env, grant)
    assert final["resultado"] == "completada" and final["fase_desde_comando"] is True


def test_etapa_ignores_false_homed_state_while_tilting(env):
    # El firmware responde "Exp Reiniciado" mientras la rampa sube (com3).
    env.lr.scripts["ang"] = [STATE_HOMED] * 10_000
    grant = env.acquire()
    call(env, "post", "/inclinar", grant, data={"angulo": "5"})
    deadline = time.monotonic() + 2
    body = estado(env, grant)
    while body["fase"] != STATE_HOMED and time.monotonic() < deadline:
        time.sleep(0.01)
        body = estado(env, grant)
    assert body["resultado"] == "en_curso"
    assert body["fase"] == STATE_HOMED  # dato crudo, se mantiene para diagnóstico
    assert body["etapa"] == "Inclinando a 5°"
    env.lr.pending = ["Base lista"]
    final = wait_result(env, grant)
    assert final["resultado"] == "completada" and final["etapa"] == "Base lista"


def test_etapa_of_an_experiment_follows_the_return(env):
    grant = env.acquire()
    assert call(env, "get", "/iniciar", grant).status_code == 202
    final = wait_result(env, grant)
    assert final["resultado"] == "completada" and final["etapa"] == STATE_HOMED


def test_healthz_is_degraded_when_a_registered_check_fails(env):
    env.app.extensions.setdefault("health_checks", {})["mqtt"] = lambda: False
    r = env.client.get("/healthz")
    assert r.status_code == 503
    assert r.get_json()["status"] == "degraded"
    assert r.get_json()["checks"] == {"mqtt": False}
    env.app.extensions["health_checks"]["mqtt"] = lambda: True
    r = env.client.get("/healthz")
    assert (r.status_code, r.get_json()["status"], r.get_json()["checks"]) == (200, "ok", {"mqtt": True})


# --------------------------------------------- resultados lo antes posible
def test_iniciar_reports_results_and_advances_the_capture_on_every_poll(env):
    grant = env.acquire()
    r = call(env, "get", "/iniciar", grant)
    assert r.get_json()["resultados"] == "pendientes"
    final = wait_result(env, grant)
    assert final["resultados"] == "listos"
    # avanzarExperimento recibe cada estado leído, en orden.
    assert "Reiniciando Exp" in env.lr.avances
    assert env.lr.avances.index("Reiniciando Exp") < env.lr.avances.index("Exp Reiniciado")


def test_results_field_is_only_for_the_session_that_started_the_experiment(env):
    first = env.acquire("alice")
    call(env, "get", "/iniciar", first)
    wait_result(env, first)
    env.client.post("/resource/release", headers=lease_headers(first))
    second = env.acquire("bob")
    assert estado(env, second)["resultados"] is None
    call(env, "post", "/inclinar", second, data={"angulo": "5"})
    assert wait_result(env, second)["resultados"] is None


def test_graphs_are_served_while_the_ramp_is_still_returning(env):
    env.lr.gate = threading.Event()  # la rampa sigue volviendo
    grant = env.acquire()
    call(env, "get", "/iniciar", grant)
    assert call(env, "get", "/grafica-sensores", grant).status_code == 409  # pendientes
    env.lr.resultado = {"estado": "listos", "motivo": None, "fuente": "barreras"}  # llegaron los datos
    r = call(env, "get", "/grafica-sensores", grant)
    assert r.status_code == 200 and r.mimetype == "image/png"
    assert estado(env, grant)["resultado"] == "en_curso"
    assert estado(env, grant)["resultados"] == "listos"


def test_iniciar_ignores_homed_state_until_the_ramp_was_seen_returning(built):
    env = built(operations_options={"confirmacion_min_s": 0.0})
    # La base informa "Exp Reiniciado" sin haber pasado por "Reiniciando Exp".
    env.lr.scripts["com1"] = ["Exp Reiniciado", "Exp Reiniciado", "Reiniciando Exp", "Exp Reiniciado"]
    grant = env.acquire()
    call(env, "get", "/iniciar", grant)
    final = wait_result(env, grant)
    assert final["resultado"] == "completada"
    assert env.lr.avances[:2] == ["Exp Reiniciado", "Exp Reiniciado"]  # no confirmó ahí
    assert env.lr.avances[-1] == "Exp Reiniciado" and "Reiniciando Exp" in env.lr.avances


@pytest.mark.parametrize("angulo", ["10.5", "15"])
def test_angles_above_10_are_rejected(env, angulo):
    grant = env.acquire()
    r = call(env, "post", "/inclinar", grant, data={"angulo": angulo})
    assert (r.status_code, r.get_json()["code"]) == (400, "E02")
