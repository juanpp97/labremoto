import io
import logging
import threading
import time
from typing import Callable, Iterator

from PIL import Image

logger = logging.getLogger("hardware.camera")

BOUNDARY_PART = b"--frame\r\nContent-Type: image/webp\r\n\r\n"


class CameraHub:
    """Único dueño del dispositivo de video.

    Un solo hilo abre la cámara y publica el último frame; cada stream HTTP solo lee
    ese frame. Así dos streams simultáneos (recarga, doble pestaña, el stream anterior
    todavía abierto) nunca abren el dispositivo dos veces ("recurso en uso").

    El hilo arranca con el primer espectador y cierra el dispositivo cuando no queda
    ninguno durante `idle_timeout` segundos (la gracia evita reabrir en una recarga).
    Si un espectador llega mientras el hilo se está cerrando, espera a que el
    dispositivo se libere antes de abrirlo de nuevo.
    """

    def __init__(
        self,
        reader_factory: Callable[[], object],
        size=(400, 350),
        idle_timeout: float = 3.0,
        retry_wait: float = 2.0,
    ):
        self._factory = reader_factory
        self._size = size
        self._idle_timeout = idle_timeout
        self._retry_wait = retry_wait
        self._cond = threading.Condition()
        self._viewers = 0
        self._idle_since = time.monotonic()
        self._frame = None
        self._seq = 0
        self._thread = None
        self._stopping = False

    # ------------------------------------------------------------- espectadores
    def stream(self, still_allowed: Callable[[], bool], frame_rate: float) -> Iterator[bytes]:
        """Partes multipart mientras `still_allowed()` sea verdadero.

        Es un generador: el alta del espectador ocurre en el primer `next()` y la baja
        en el `finally` (fin del lease o cliente que corta), siempre en pareja.
        """
        self._join()
        try:
            last = None
            while still_allowed():
                with self._cond:
                    if self._seq == last or self._frame is None:
                        self._cond.wait(timeout=1.0)
                    frame, seq = self._frame, self._seq
                if frame is None or seq == last:
                    continue
                last = seq
                yield BOUNDARY_PART + frame + b"\r\n"
                time.sleep(1 / frame_rate)
        finally:
            self._leave()

    @property
    def viewers(self) -> int:
        with self._cond:
            return self._viewers

    def is_running(self) -> bool:
        with self._cond:
            return self._thread is not None

    def _join(self) -> None:
        while True:
            with self._cond:
                if self._thread is None:
                    self._thread = threading.Thread(
                        target=self._run, name="camera", daemon=True
                    )
                    self._thread.start()
                if not self._stopping:
                    self._viewers += 1
                    return
                closing = self._thread
            # El hilo anterior está liberando el dispositivo: esperar a que termine.
            closing.join()

    def _leave(self) -> None:
        with self._cond:
            self._viewers -= 1
            if self._viewers == 0:
                self._idle_since = time.monotonic()

    # ------------------------------------------------------------- hilo dueño
    def _should_stop_locked(self) -> bool:
        if self._viewers == 0 and time.monotonic() - self._idle_since >= self._idle_timeout:
            self._stopping = True
        return self._stopping

    def _run(self) -> None:
        try:
            while True:
                with self._cond:
                    if self._should_stop_locked():
                        return
                if self._capture():
                    return
                time.sleep(self._retry_wait)
        finally:
            with self._cond:
                self._thread = None
                self._stopping = False
                self._frame = None
                self._cond.notify_all()

    def _capture(self) -> bool:
        """Lee frames hasta quedarse sin espectadores (True) o hasta un error (False)."""
        reader = None
        try:
            reader = self._factory()
            for frame in reader:
                output = io.BytesIO()
                Image.fromarray(frame).resize(self._size).save(output, format="WEBP")
                with self._cond:
                    self._frame = output.getvalue()
                    self._seq += 1
                    self._cond.notify_all()
                    if self._should_stop_locked():
                        return True
            logger.warning("la cámara dejó de entregar frames; se reabre")
        except Exception:
            logger.exception("error de cámara; se reintenta en %ss", self._retry_wait)
        finally:
            if reader is not None:
                close = getattr(reader, "close", None)
                if close is not None:
                    try:
                        close()
                    except Exception:
                        logger.exception("error al cerrar la cámara")
        return False
