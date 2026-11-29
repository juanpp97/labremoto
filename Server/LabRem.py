"""Comunicación MQTT con el prototipo y captura de las mediciones del experimento.

El cálculo de los resultados y los gráficos están en calculo.py (funciones puras).

Captura del experimento (ver prepararExperimento):
  - Las mediciones solo se aceptan durante /iniciar. El firmware también publica tiempos de
    barrera al reiniciar la rampa, con valores sin sentido: fuera de un experimento se
    descartan.
  - Los resultados se calculan apenas están los datos (avanzarExperimento), sin esperar a
    que la rampa termine de volver: así los gráficos están listos lo antes posible.
  - Si faltan muestras del móvil, se piden con com8 mientras la rampa vuelve a 0°.
"""
import functools
import logging
import math
import threading
import time

import paho.mqtt.client as mqtt
from parse import parse

import calculo

logger = logging.getLogger("labrem.mqtt")

# Temas donde se realiza la comunicacion entre la raspi y los micros:
# topic_comandos_cin:       Para enviar comandos, se envian a los 2 micros
# topic_tiempo_cin:         Para recibir los tiempos de los sensores de barrera
# topic_tiempo_cin_movil:   Para recibir los datos del acelerometro
# topic_info:               Para recibir el estado de la base
topic_comandos_cin = "/labRem/cinematica/baseCom"
topic_tiempo_cin = "/labRem/cinematica/baseTiempo"
topic_tiempo_cin_movil = "/labRem/cinematica/movilDatos"
topic_info = "/labRem/cinematica/baseInfo"

N_SAMPLES = calculo.N_SAMPLES
ANGULO_MAXIMO = 10.0
# Pedidos de datos al móvil (com8) mientras la rampa vuelve, si faltan muestras.
MAX_PEDIDOS_MOVIL = 3
INTERVALO_PEDIDO_MOVIL_S = 3.0

# Ángulo de la última inclinación (lo usa la aceleración teórica).
Ang = 0.0

# Estado de la base y momento (time.monotonic) en que llegó. None: nunca llegó.
estado_base = ''
estado_ts = None

# Bloqueo de comandos (heredado, sin uso)
comBlock = False


class AnguloInvalidoError(Exception):
    pass


class TimeOutError(Exception):
    pass


# ============================================================ captura del experimento
class _Experimento:
    """Mediciones de UN experimento. Lo comparten el hilo MQTT y el hilo de la operación."""

    def __init__(self, angulo):
        self.angulo = angulo
        self.tiempos = None  # 4 tiempos parciales (ms) válidos
        self.t = [0.0] * N_SAMPLES  # acelerómetro: tiempo (ms)
        self.ax = [0.0] * N_SAMPLES  # aceleración en x (g)
        self.az = [0.0] * N_SAMPLES
        self.recibidas = set()  # índices de muestra recibidos
        self.vio_vuelta = False  # la base ya informó "Reiniciando Exp"
        self.pedidos_movil = 0
        self.ultimo_pedido = None

    def movil_completo(self):
        return len(self.recibidas) == N_SAMPLES

    def muestras(self):
        return calculo.MuestrasMovil(t_ms=list(self.t), ax_g=list(self.ax))


_lock = threading.RLock()
_exp = None  # _Experimento en curso, o None fuera de /iniciar
# Resultado del último experimento. estado: "pendientes" | "listos" | "invalidos".
_resultado = {"estado": "invalidos", "motivo": "Todavía no se realizó ningún experimento.", "calculo": None}


def _publicar_resultado(estado, motivo=None, calculo_=None):
    global _resultado
    _resultado = {"estado": estado, "motivo": motivo, "calculo": calculo_}


# ============================================================ callbacks MQTT
# _callback_seguro:
# Una excepción dentro de un callback de MQTT mata el hilo de paho: desde ese momento el
# servidor deja de recibir el estado de la base. Se registra el error con el mensaje crudo
# y el hilo sigue funcionando.
def _callback_seguro(fn):
    @functools.wraps(fn)
    def wrapper(client, userdata, message):
        try:
            fn(client, userdata, message)
        except Exception:
            logger.exception("error procesando el mensaje de %s: %r", message.topic, message.payload)
    return wrapper


# on_connect callback:
# Cuando se conecta al servidor se subscribe a los temas donde se reciben datos.
# El segundo argumento es el QoS. Valores: 0, 1 o 2
def on_connect(client, userdata, flags, rc):
    client.subscribe(topic_tiempo_cin, 0)
    client.subscribe(topic_tiempo_cin_movil, 2)
    client.subscribe(topic_info, 2)
    print("Connected to MQTT broker with result code " + str(rc))


# tiempoRecibidoBase:
# Los 4 tiempos parciales (ms) entre barreras. La base los publica al terminar la vuelta
# de la rampa a 0°, y también al reiniciar (com4) aunque no haya habido experimento.
@_callback_seguro
def tiempoRecibidoBase(client, userdata, message):
    with _lock:
        exp = _exp
        if exp is None:
            logger.warning("tiempos de barrera fuera de un experimento, descartados: %r", message.payload)
            return
        ph = parse("b'{},{},{},{}'", str(message.payload))
        if ph is None:
            _publicar_resultado("invalidos", "Tiempos de barrera con formato inválido.")
            logger.warning("tiempos de barrera con formato inválido: %r", message.payload)
            return
        tiempos = [float(x) for x in ph]
        motivo = calculo.validar_tiempos(tiempos)
        if motivo:
            _publicar_resultado("invalidos", motivo)
            logger.warning("tiempos de barrera inválidos (%s): %r", motivo, message.payload)
            return
        exp.tiempos = tiempos


# datoRecibidoMovil:
# Cada muestra del acelerómetro llega como "índice, t (ms), ax (mg), az (mg)". Son 200 por
# experimento (100 Hz); el móvil empieza a enviarlas ~2 s después de com1. Con com8 las
# reenvía: una muestra repetida pisa a la anterior con el mismo índice.
@_callback_seguro
def datoRecibidoMovil(client, userdata, message):
    with _lock:
        exp = _exp
        if exp is None:
            return
        ph = parse("b'{},{},{},{}'", str(message.payload))
        if ph is None:
            logger.warning("muestra del acelerómetro con formato inválido: %r", message.payload)
            return
        indice = int(ph[0])
        t, ax, az = (float(x) for x in ph[1:])
        if not 0 <= indice < N_SAMPLES or not all(map(math.isfinite, (t, ax, az))):
            logger.warning("muestra del acelerómetro fuera de rango: %r", message.payload)
            return
        exp.t[indice] = t
        exp.ax[indice] = ax / 1000  # mg -> g
        exp.az[indice] = az / 1000
        exp.recibidas.add(indice)


# infoRecibida:
# Se usa para recibir el estado de la base. y lo guarda en una variable global
# Estados posibles:                                                     Listo para recibir comandos?
#       "Iniciando Exp..."      Cuando se suelta el movil               NO
#       "Exp Terminado"         Cuando se disparan los 4 sensores       NO
#       "Posicionando base"     Cuando se esta inclinando el riel       NO
#       "Base lista"            Cuando termina de inclinar la rampa     SI
#       "Reiniciando Exp"       Cuando la rampa esta volviendo a 0      NO
#       "Exp Reiniciado"        Cuando la rampa termina de volver a 0   SI
#       "ESPERANDO COMANDO   "  Cuando inicia el micro                  SI
# OJO: durante com3 el firmware informa "Exp Reiniciado" con la rampa todavía subiendo.
@_callback_seguro
def infoRecibida(client, userdata, message):
    global estado_base, estado_ts
    estado_base = parse("b'{}'", str(message.payload))[0]
    estado_ts = time.monotonic()


# Configuracion del cliente MQTT
broker = "10.42.0.1"
client = mqtt.Client()
client.on_connect = on_connect
client.message_callback_add(topic_tiempo_cin, tiempoRecibidoBase)
client.message_callback_add(topic_tiempo_cin_movil, datoRecibidoMovil)
client.message_callback_add(topic_info, infoRecibida)


# conectar:
# Funcion para conectarse al servidor MQTT.
# Es necesario ejecutarla una vez para poder enviar y recibir comandos
def conectar():
    client.connect(broker, 1883, 60)
    client.loop_start()


# mqttConectado:
# True si hay conexión con el broker y el hilo de red de paho sigue vivo.
def mqttConectado():
    hilo = getattr(client, "_thread", None)
    return bool(client.is_connected() and hilo is not None and hilo.is_alive())


# ============================================================ experimento (lo usa operations.py)
def prepararExperimento():
    """Abre la captura de un experimento (antes de com1). Descarta datos anteriores."""
    global _exp
    with _lock:
        _exp = _Experimento(Ang)
        _publicar_resultado("pendientes", "El experimento todavía no terminó.")


def _calcular_locked(exp, usar_movil):
    try:
        r = calculo.calcular(exp.tiempos, exp.angulo, exp.muestras() if usar_movil else None)
    except Exception:
        logger.exception("no se pudieron calcular los resultados: tiempos=%r", exp.tiempos)
        _publicar_resultado("invalidos", "No se pudieron procesar las mediciones.")
        return
    _publicar_resultado("listos", None, r)
    logger.info("resultados listos (fuente: %s, muestras del móvil: %d)", r.fuente, len(exp.recibidas))


def avanzarExperimento(estado=None):
    """Avanza la captura según el estado de la base. Lo llama la operación en cada consulta.

    - Si faltan muestras del móvil cuando la rampa ya vuelve (o ya llegaron los tiempos),
      las pide con com8, hasta MAX_PEDIDOS_MOVIL veces cada INTERVALO_PEDIDO_MOVIL_S.
    - Calcula apenas están los tiempos y el móvil completo, o cuando se agotaron los pedidos.
    """
    pedir = False
    with _lock:
        exp = _exp
        if exp is None or _resultado["estado"] != "pendientes":
            return
        if estado == "Reiniciando Exp":
            exp.vio_vuelta = True
        ahora = time.monotonic()
        quieto = exp.ultimo_pedido is None or ahora - exp.ultimo_pedido >= INTERVALO_PEDIDO_MOVIL_S
        if (exp.vio_vuelta or exp.tiempos) and not exp.movil_completo():
            if exp.pedidos_movil < MAX_PEDIDOS_MOVIL and quieto:
                exp.pedidos_movil += 1
                exp.ultimo_pedido = ahora
                pedir = True
        if exp.tiempos is not None:
            if exp.movil_completo():
                _calcular_locked(exp, usar_movil=True)
            elif exp.pedidos_movil >= MAX_PEDIDOS_MOVIL and quieto:
                _calcular_locked(exp, usar_movil=False)
    if pedir:
        logger.info("faltan muestras del móvil (%d/%d): se piden con com8", len(exp.recibidas), N_SAMPLES)
        client.publish(topic_comandos_cin, "com8")


def finalizarExperimento(espera_max=INTERVALO_PEDIDO_MOVIL_S):
    """Cierra la captura al terminar /iniciar (con cualquier resultado).

    Espera hasta `espera_max` s a que estén los datos; después calcula con lo que haya
    (sin móvil completo, con las barreras) o marca el experimento como inválido.
    """
    global _exp
    limite = time.monotonic() + espera_max
    while time.monotonic() < limite:
        avanzarExperimento(estado_base)
        if _resultado["estado"] != "pendientes":
            break
        time.sleep(0.1)
    with _lock:
        exp, _exp = _exp, None
        if exp is not None and _resultado["estado"] == "pendientes":
            if exp.tiempos is not None:
                _calcular_locked(exp, usar_movil=exp.movil_completo())
            else:
                _publicar_resultado("invalidos", "No llegaron los tiempos de las barreras.")
                logger.warning("el experimento terminó sin tiempos de barrera")


def resultadosExperimento():
    """{"estado": "pendientes"|"listos"|"invalidos", "motivo": str|None, "fuente": str|None}"""
    r = _resultado
    c = r["calculo"]
    return {"estado": r["estado"], "motivo": r["motivo"], "fuente": c.fuente if c else None}


def calculoExperimento():
    """El calculo.Resultado del último experimento válido, o None."""
    return _resultado["calculo"]


# ============================================================ comandos
# enviarComandoBM:
# args:
#       topic: tema a donde enviar el mensaje
#       message: mensaje a enviar
#       timeout: tiempo maximo de espera en segundos
# Envia el comando en modo bloqueante solo si la base esta lista. Es recomendable usarlo para manejar la base
# devuelve 1 si el comando se envio y la base esta lista
# devuelve 0 si el comando no se envio porque la base no esta lista
# lanza TimeOutError si se excedio el timeout.
def enviarComandoBM(topic, message, timeout, target=0):
    if not consultarEstado():
        return 0
    client.publish(topic, message)
    t0 = time.time()
    t1 = time.time
    while timeout > (t1() - t0):
        if consultarEstado(target):
            return 1
    raise TimeOutError("Tiempo de espera agotado")


# consultarEstado:
# Esta funcion consulta el estado de la base.
# Devuelve True si la base esta lista para recibir comandos
# False de lo contrario
# Toma un argumento target, que indica el estado de la base que se espera. Por defecto espera cualquier estado de listo
def consultarEstado(target=0):
    client.publish(topic_comandos_cin, "com5")
    time.sleep(0.2)
    if target == 0:
        return estado_base in ('Base lista', 'Exp Reiniciado', "ESPERANDO COMANDO   ")
    return estado_base == target


# validarAngulo:
# Devuelve el angulo como float. Lanza ValueError si no es un numero y
# AnguloInvalidoError si esta fuera de rango (0 a 10).
def validarAngulo(angulo):
    ang = float(angulo)
    if ang > ANGULO_MAXIMO or ang < 0:
        raise AnguloInvalidoError("Ángulo Inválido")
    return ang


# enviarInclinacion:
# Publica com3 sin esperar. Guarda el angulo en Ang (lo usa la aceleración teórica).
def enviarInclinacion(angulo):
    global Ang
    Ang = validarAngulo(angulo)
    client.publish(topic_comandos_cin, "com3 ang {}".format(Ang))


# enviarComando:
# Publica un comando sin esperar respuesta (com1, com4, ...).
def enviarComando(mensaje):
    client.publish(topic_comandos_cin, mensaje)


# hardReset
# Realiza el reinicio completo de los microcontroladores
def hardReset():
    client.publish(topic_comandos_cin, "com6")


# ============================================================ gráficos
# Generadores de un PNG cada uno (las rutas los consumen enteros).
def _grafico(dibujar):
    r = calculoExperimento()
    if r is None:
        raise RuntimeError("no hay resultados válidos")
    yield dibujar(r)


def GraficarDatos():
    return _grafico(calculo.grafico_sensores)


def GraficarDatos_accel():
    return _grafico(calculo.grafico_aceleracion)


def GraficarDatos_vel():
    return _grafico(calculo.grafico_velocidad)


def GraficarDatos_esp():
    return _grafico(calculo.grafico_espacio)


# Comandos posibles:
# com0      ->  noop
# com1      ->  Iniciar experimento, lo reinicia, envia la telemetria
# com2      ->  Enviar telemetria
# com3 ang  ->  Inclinar rampa a ang grados (0 a 10)
# com4      ->  Reinicia el experimento
# com5      ->  Consulta el estado del micro
# com6      ->  Resetea los micros
# com7      ->  Pone el movil en deepSleep. Despues no se como sacarlo de ahi, asi que es
#               equivalente a apagarlo para ahorrar bateria
# com8      ->  Pide los datos al movil y solo al movil
