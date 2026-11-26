"""Operaciones asincrónicas de la base (inclinar, iniciar, reiniciar).

El pedido HTTP solo verifica que la base esté lista y publica el comando; después
responde. Un hilo sigue el movimiento consultando com5 cada `poll` segundos, siempre
dentro de HardwareController.run (io_lock + fencing por época), y guarda el último
estado conocido. GET /estado-base solo lee ese estado: no habla con la base.

Mientras una operación está en curso:
  - ningún otro comando ni gráfico entra al hardware (409 E04),
  - si el lease termina, el seguimiento se corta enseguida y libera el io_lock para
    que safe_state lleve la base a 0 (la base termina su movimiento por su cuenta).

El firmware no informa el ángulo real: el avance es una estimación por tiempo
(`segundos_por_grado`). Solo la fase (texto de com5) es un dato real.
"""
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

logger = logging.getLogger("hardware.operations")

EN_CURSO = "en_curso"
COMPLETADA = "completada"
TIMEOUT = "timeout"
CANCELADA = "cancelada"
ERROR = "error"

STATE_TILTED = "Base lista"
STATE_HOMED = "Exp Reiniciado"

MAX_ANGLE = 15.0
PROGRESS_CAP = 0.95  # la barra no llega a 100 % hasta que la base confirma


class OperationBusy(Exception):
    """Ya hay una operación en curso."""


class BaseNotReady(Exception):
    """La base no está lista para recibir comandos."""


@dataclass
class Plan:
    """Lo que hay que hacer y cuánto se espera que tarde."""

    nombre: str
    comando: Callable[[], None]
    objetivo: str  # estado de com5 que da la operación por terminada
    desde: Optional[float]  # ángulo de partida (None si se desconoce)
    hasta: float
    espera_s: float  # tiempo antes de que la rampa empiece a moverse
    movimiento_s: float
    estimado_s: float
    limite_s: float


@dataclass
class _Op:
    plan: Plan
    epoch: int
    resultado: str = EN_CURSO
    inicio: Optional[float] = None  # momento en que se publicó el comando
    fin: Optional[float] = None
    fase: Optional[str] = None
    fase_ts: Optional[float] = None
    vio_intermedio: bool = False
    mensaje: Optional[str] = None
    started: threading.Event = field(default_factory=threading.Event)
    start_error: Optional[BaseException] = None


class OperationRunner:
    def __init__(
        self,
        lr,
        segundos_por_grado: float = 2.0,
        margen_s: float = 3.0,
        experimento_s: float = 6.0,
        poll: float = 1.0,
        confirmacion_min_s: float = 2.0,
        factor_limite: float = 1.5,
        margen_limite_s: float = 10.0,
        espera_inicio_s: float = 30.0,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self._lr = lr
        self._spd = segundos_por_grado
        self._margen = margen_s
        self._experimento = experimento_s
        self._poll = poll
        self._confirmacion_min = confirmacion_min_s
        self._factor_limite = factor_limite
        self._margen_limite = margen_limite_s
        self._espera_inicio = espera_inicio_s
        self._now = monotonic
        self._sleep = sleep
        self._lock = threading.Lock()
        self._op: Optional[_Op] = None
        self._thread: Optional[threading.Thread] = None
        # Ángulo estimado de la base y época en la que se conoció. Cada fin de lease
        # corre safe_state (base a 0): en una época nueva se parte de 0.
        self._angulo: Optional[float] = 0.0
        self._angulo_epoch: Optional[int] = None

    # ------------------------------------------------------------------ planes
    def _plan(self, nombre, comando, objetivo, desde, hasta, espera_s) -> Plan:
        delta = abs(hasta - desde) if desde is not None else MAX_ANGLE
        movimiento = self._spd * delta
        estimado = self._margen + espera_s + movimiento
        limite = estimado * self._factor_limite + self._margen_limite
        return Plan(nombre, comando, objetivo, desde, hasta, espera_s, movimiento, estimado, limite)

    def plan_inclinar(self, epoch: int, angulo: float) -> Plan:
        lr = self._lr
        return self._plan(
            "inclinar", lambda: lr.enviarInclinacion(angulo), STATE_TILTED,
            self._angulo_en(epoch), angulo, 0.0,
        )

    def plan_iniciar(self, epoch: int) -> Plan:
        lr = self._lr
        # com1 suelta el móvil y después la rampa vuelve sola a 0.
        return self._plan(
            "iniciar", lambda: lr.enviarComando("com1"), STATE_HOMED,
            self._angulo_en(epoch), 0.0, self._experimento,
        )

    def plan_reiniciar(self, epoch: int) -> Plan:
        lr = self._lr
        return self._plan(
            "reiniciar", lambda: lr.enviarComando("com4"), STATE_HOMED,
            self._angulo_en(epoch), 0.0, 0.0,
        )

    def _angulo_en(self, epoch: int) -> Optional[float]:
        with self._lock:
            return self._angulo_en_locked(epoch)

    def _angulo_en_locked(self, epoch: int) -> Optional[float]:
        if self._angulo_epoch != epoch:
            return 0.0
        return self._angulo

    # ------------------------------------------------------------------ inicio
    def busy(self) -> bool:
        with self._lock:
            return self._op is not None and self._op.resultado == EN_CURSO

    def start(self, run, lease, still_current: Callable[[], bool], plan: Plan) -> None:
        """Arranca la operación y vuelve cuando el comando ya se publicó.

        `run` es HardwareController.run. Lanza OperationBusy, BaseNotReady o lo que
        lance `run` antes de publicar (p. ej. LeaseRevoked).
        """
        op = _Op(plan=plan, epoch=lease.epoch)
        with self._lock:
            if self._op is not None and self._op.resultado == EN_CURSO:
                raise OperationBusy()
            previous, self._op = self._op, op
            # Mientras tanto el ángulo es desconocido; se fija al terminar.
            self._angulo, self._angulo_epoch = None, lease.epoch

        thread = threading.Thread(
            target=self._body, args=(run, lease, still_current, op),
            name=f"op-{plan.nombre}", daemon=True,
        )
        self._thread = thread
        thread.start()
        if not op.started.wait(self._espera_inicio):
            return  # sigue esperando el hardware; el estado lo informa /estado-base
        if op.start_error is not None:
            with self._lock:
                if self._op is op:
                    self._op = previous
                    self._angulo, self._angulo_epoch = plan.desde, lease.epoch
            raise op.start_error

    def _body(self, run, lease, still_current, op: _Op) -> None:
        try:
            run(lease, lambda: self._execute(op, still_current))
        except BaseException as e:  # noqa: BLE001 - se informa por la API
            if not op.started.is_set():
                op.start_error = e
                op.started.set()
                return
            logger.exception("operación %s falló", op.plan.nombre)
            self._finish(op, ERROR, "Error de comunicación con la base")

    def _execute(self, op: _Op, still_current) -> None:
        lr = self._lr
        if not lr.consultarEstado():
            op.start_error = BaseNotReady()
            op.started.set()
            return
        op.plan.comando()
        with self._lock:
            op.inicio = self._now()
        op.started.set()
        self._track(op, still_current)

    # ------------------------------------------------------------- seguimiento
    def _track(self, op: _Op, still_current) -> None:
        lr, objetivo = self._lr, op.plan.objetivo
        while True:
            if not still_current():
                self._finish(op, CANCELADA, "La sesión terminó durante la operación")
                return
            t0 = self._now()
            llego = lr.consultarEstado(objetivo)  # publica com5 y lee la respuesta
            estado = lr.estado_base
            with self._lock:
                op.fase, op.fase_ts = estado, self._now()
                if estado != objetivo:
                    op.vio_intermedio = True
                transcurrido = op.fase_ts - op.inicio
                # Una respuesta vieja podría traer el estado objetivo de antes del
                # comando: se exige ver un estado intermedio o un mínimo de tiempo.
                confirmado = llego and (op.vio_intermedio or transcurrido >= self._confirmacion_min)
            if confirmado:
                self._finish(op, COMPLETADA, None)
                return
            if transcurrido >= op.plan.limite_s:
                self._finish(op, TIMEOUT, "La base no confirmó a tiempo")
                return
            self._sleep(max(0.0, self._poll - (self._now() - t0)))

    def _finish(self, op: _Op, resultado: str, mensaje: Optional[str]) -> None:
        with self._lock:
            op.resultado, op.mensaje, op.fin = resultado, mensaje, self._now()
            if self._op is op:
                if resultado == COMPLETADA:
                    self._angulo = op.plan.hasta
                self._angulo_epoch = op.epoch
        logger.info(
            "operación %s: %s", op.plan.nombre, resultado,
            extra={"event": "base_operation", "operation": op.plan.nombre, "result": resultado},
        )

    # ------------------------------------------------------------------ estado
    def snapshot(self, epoch: int) -> dict:
        with self._lock:
            op = self._op if self._op is not None and self._op.epoch == epoch else None
            angulo = self._angulo_en_locked(epoch)
            now = self._now()
            if op is None:
                return {
                    "operacion": None, "resultado": None, "fase": None, "fase_hace_s": None,
                    "angulo_estimado": angulo, "mensaje": None,
                }
            return _describe(op, now, angulo)


def _describe(op: _Op, now: float, angulo_actual: Optional[float]) -> dict:
    p = op.plan
    base = {
        "operacion": p.nombre,
        "resultado": op.resultado,
        "fase": op.fase,
        "fase_hace_s": round(now - op.fase_ts, 1) if op.fase_ts is not None else None,
        "desde": p.desde,
        "hasta": p.hasta,
        "estimado_s": round(p.estimado_s, 1),
        "mensaje": op.mensaje,
    }
    if op.inicio is None:  # esperando el hardware
        return {**base, "transcurrido_s": 0.0, "progreso": 0.0, "restante_s": round(p.estimado_s, 1),
                "demorado": False, "angulo_estimado": p.desde}
    fin = op.fin if op.fin is not None else now
    transcurrido = fin - op.inicio
    if op.resultado == COMPLETADA:
        progreso, angulo = 1.0, p.hasta
    else:
        progreso = min(PROGRESS_CAP, transcurrido / p.estimado_s) if p.estimado_s > 0 else PROGRESS_CAP
        angulo = _angulo_estimado(p, transcurrido) if op.resultado == EN_CURSO else angulo_actual
    return {
        **base,
        "transcurrido_s": round(transcurrido, 1),
        "progreso": round(progreso, 3),
        "restante_s": round(max(0.0, p.estimado_s - transcurrido), 1) if op.resultado == EN_CURSO else 0.0,
        "demorado": op.resultado == EN_CURSO and transcurrido > p.estimado_s,
        "angulo_estimado": None if angulo is None else round(angulo, 1),
    }


def _angulo_estimado(p: Plan, transcurrido: float) -> Optional[float]:
    if p.desde is None:
        return None
    if p.movimiento_s <= 0:
        return p.hasta
    frac = (transcurrido - p.espera_s) / p.movimiento_s
    frac = max(0.0, min(PROGRESS_CAP, frac))
    return p.desde + (p.hasta - p.desde) * frac
