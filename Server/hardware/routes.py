from flask import Blueprint, Response, current_app, jsonify, request

from lease.flask_api import lease_required

from .camera import CameraHub
from .operations import BaseNotReady, BaseSinConexion, OperationBusy, OperationRunner


def _default_reader_factory():
    import imageio as iio  # import tardío: solo hace falta con la cámara real

    return iio.get_reader("<video0>")


def create_hardware_blueprint(
    lr,
    camera_reader_factory=None,
    frame_rate=30,
    camera_idle_timeout=3.0,
    operations=None,
):
    """Rutas que operan el hardware. `lr` es el módulo LabRem (o un fake en tests).

    Todo acceso físico pasa por HardwareController.run (fencing por epoch).
    inclinar/iniciar/reiniciar son asincrónicos: responden 202 apenas se publica el
    comando y el avance se consulta en GET /estado-base (ver hardware/operations.py).
    La cámara es otro dispositivo (webcam, no MQTT): se autoriza con el
    stream_token del lease y no pasa por el io_lock. Un único CameraHub abre el
    dispositivo y lo comparte entre streams.
    """
    bp = Blueprint("hardware", __name__)
    camera_hub = CameraHub(
        camera_reader_factory or _default_reader_factory, idle_timeout=camera_idle_timeout
    )
    ops = operations or OperationRunner(lr)

    def _hardware():
        return current_app.extensions["lease_hardware"]

    def _busy():
        return jsonify(msg="Hay una operación en curso", code="E04"), 409

    def _start(lease, make_plan):
        manager = current_app.extensions["lease_manager"]
        epoch = lease.epoch
        try:
            ops.start(
                _hardware().run, lease, lambda: manager.is_current(epoch), make_plan(epoch)
            )
        except OperationBusy:
            return _busy()
        except BaseNotReady:
            return jsonify(msg="La base no está lista", code="E01"), 400
        except BaseSinConexion:
            return jsonify(msg="Sin comunicación con la base", code="E06"), 503
        return jsonify(_estado(epoch)), 202

    def _estado(epoch):
        snap = ops.snapshot(epoch)
        # Estado de los resultados del experimento de ESTA sesión (para pedir los gráficos
        # apenas estén listos, aunque la rampa todavía esté volviendo).
        snap["resultados"] = (
            lr.resultadosExperimento()["estado"] if ops.experimento_de(epoch) else None
        )
        return snap

    @bp.post("/inclinar")
    @lease_required
    def inclinar(lease):
        try:
            angulo = lr.validarAngulo(request.form.get("angulo", 0))
        except lr.AnguloInvalidoError as e:
            return jsonify(msg=str(e), code="E02"), 400
        except (TypeError, ValueError):
            return jsonify(msg="Ángulo Inválido", code="E02"), 400
        return _start(lease, lambda epoch: ops.plan_inclinar(epoch, angulo))

    @bp.get("/iniciar")
    @lease_required
    def iniciar(lease):
        return _start(lease, ops.plan_iniciar)

    @bp.get("/reiniciar")
    @lease_required
    def reiniciar(lease):
        return _start(lease, ops.plan_reiniciar)

    @bp.get("/estado-base")
    @lease_required
    def estado_base(lease):
        # Solo lee el último estado conocido: no publica com5.
        return jsonify(_estado(lease.epoch))

    def _add_graph(rule, endpoint, func_name):
        @lease_required
        def view(lease):
            # Los gráficos no tocan el hardware: se dibujan desde el resultado ya calculado
            # (inmutable), así que no esperan el io_lock ni a que termine una operación.
            resultado = lr.resultadosExperimento()
            if resultado["estado"] != "listos":
                return jsonify(msg=resultado["motivo"], code="E05"), 409
            data = b"".join(getattr(lr, func_name)())
            return Response(data, mimetype="image/png")

        bp.add_url_rule(rule, endpoint, view)

    _add_graph("/grafica-sensores", "grafica_sensores", "GraficarDatos")
    _add_graph("/resultados/grafica-aceleracion", "grafica_aceleracion", "GraficarDatos_accel")
    _add_graph("/resultados/grafica-velocidad", "grafica_velocidad", "GraficarDatos_vel")
    _add_graph("/resultados/grafica-espacio", "grafica_espacio", "GraficarDatos_esp")

    @bp.get("/camera")
    def camera():
        manager = current_app.extensions["lease_manager"]
        epoch = manager.validate_stream(request.args.get("t"))

        return Response(
            camera_hub.stream(lambda: manager.is_current(epoch), frame_rate),
            mimetype="multipart/x-mixed-replace; boundary=frame",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    bp.camera_hub = camera_hub  # para inspección en tests
    bp.operations = ops
    return bp
