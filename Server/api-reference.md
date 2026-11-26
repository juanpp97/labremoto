# Referencia de la API

**Laboratorio Remoto de Cinemática — backend del prototipo**

Contrato HTTP completo del backend: credenciales, endpoints, cuerpos, códigos de respuesta y el flujo que debe seguir un cliente. La arquitectura interna (lease, fencing, hilos, hardware) está en [`technical.md`](technical.md).

---

## Índice

1. [Generalidades](#1-generalidades)
2. [Credenciales](#2-credenciales)
3. [Flujo de un cliente](#3-flujo-de-un-cliente)
4. [Resumen de endpoints](#4-resumen-de-endpoints)
5. [Login](#5-login)
6. [Lease](#6-lease)
7. [Base: comandos y estado](#7-base-comandos-y-estado)
8. [Resultados](#8-resultados)
9. [Cámara](#9-cámara)
10. [Administración](#10-administración)
11. [Salud](#11-salud)
12. [Errores](#12-errores)
13. [Ejemplos](#13-ejemplos)
14. [Cambios respecto de la API anterior](#14-cambios-respecto-de-la-api-anterior)

---

## 1. Generalidades

| Tema | Detalle |
|---|---|
| **URL base** | Producción: `https://labremotos.fica.unsl.edu.ar/raspi/`. Apache elimina el prefijo `/raspi` antes de reenviar a la Raspberry. |
| **Formato** | JSON, salvo los gráficos (`image/png`) y la cámara (`multipart/x-mixed-replace`). |
| **Cuerpo de los pedidos** | `POST /` espera JSON. `POST /inclinar` espera **formulario** (`application/x-www-form-urlencoded` o `multipart/form-data`), no JSON. `POST /resource/release` acepta header, JSON o formulario. El resto no lleva cuerpo. |
| **CORS** | Configurable con `CORS_ORIGINS` (default `*`). En producción frontend y API comparten dominio. |
| **Tiempos** | Todas las duraciones se expresan en **segundos**. Las fechas, en ISO 8601 con zona UTC. |
| **Idioma** | Los campos `msg` y `mensaje` están en español y se pueden mostrar al usuario tal cual. |

Hay dos formas de cuerpo de error, heredadas de dos generaciones del backend:

```json
{"msg": "La base no está lista", "code": "E01"}           // login, JWT y comandos de la base
{"error": "lease_invalid", "reason": "heartbeat_timeout"}  // lease, administración y salud
```

---

## 2. Credenciales

El backend separa **quién es el usuario** de **quién puede operar el prototipo ahora**.

![Credenciales: identidad y acceso](docs/diagrams/03-credenciales.svg)

| Credencial | Cómo se envía | Se obtiene en | Vida | Autoriza |
|---|---|---|---|---|
| **JWT** (identidad) | `Authorization: Bearer <jwt>` | `POST /` | 1 h (`JWT_LIFETIME_S`) | Pedir el lease y los endpoints de administración. **No** alcanza para mover el hardware. |
| **Lease token** (acceso) | `X-Lease-Token: <token>` | `POST /resource/acquire` | Hasta 15 min, mientras lleguen señales de vida | Comandos, estado de la base, gráficos, heartbeat y release. |
| **Stream token** (video) | `?t=<token>` en la URL | `POST /resource/acquire` | La del lease | Solo `GET /camera`. |

- El lease token y el stream token **no son intercambiables**: usar uno en lugar del otro da `401`.
- El stream token viaja en la URL porque un `<img>` no puede enviar headers; por eso tiene privilegios mínimos.
- Guardar el lease token en `sessionStorage`. Si se pierde (recarga de página), basta con volver a llamar a `acquire`: el titular recupera el mismo lease.

### Señales de vida

Un lease termina si pasan **75 s** sin señales de vida (`heartbeat_timeout`), y siempre a los **15 min** (`expires_in`), aunque lleguen señales.

| Cuenta como señal de vida | No cuenta |
|---|---|
| `POST /resource/heartbeat` | `GET /camera` (puede quedar abierto en una pestaña abandonada) |
| Todo endpoint que exige `X-Lease-Token`: comandos, `/estado-base`, gráficos | `GET /resource/status` |
| `POST /resource/acquire` del mismo titular | |

---

## 3. Flujo de un cliente

![Flujo de un cliente](docs/diagrams/19-flujo-del-cliente.svg)

**Reglas para el cliente:**

1. **Heartbeat** con el intervalo que indica el servidor (`heartbeat_every`, hoy 20 s), no con un valor fijo.
2. **Cuenta regresiva** basada en `seconds_remaining` del heartbeat, no en un reloj propio.
3. **Comandos de la base:** responden `202` y el movimiento sigue en el servidor. Consultar `GET /estado-base` cada **1 s** mientras `resultado` sea `en_curso`. No enviar otro comando ni pedir gráficos hasta entonces (responderían `409 E04`).
4. **Gráficos** después de que `/iniciar` terminó como `completada`, y **antes** de liberar la sesión.
5. **Cerrar la pestaña** (`pagehide`): liberar con `navigator.sendBeacon(url, JSON.stringify({lease_token}))`. `sendBeacon` no permite headers, por eso `release` acepta el token en el cuerpo, incluso como `text/plain`.
6. **Laboratorio ocupado:** consultar `/resource/status` cada 30 a 60 s, o según `available_in_seconds`.
7. **Ante un `401` con `reason`**, mostrar el mensaje correspondiente (ver [12.3](#123-valores-de-reason)) y volver a la pantalla inicial.

---

## 4. Resumen de endpoints

| Método | Ruta | Credencial | Señal de vida | Propósito |
|---|---|---|:---:|---|
| `POST` | `/` | — | — | Login: obtiene el JWT. |
| `POST` | `/resource/acquire` | JWT | Sí (titular) | Obtiene el lease. |
| `POST` | `/resource/heartbeat` | Lease | Sí | Señal de vida y tiempo restante. |
| `POST` | `/resource/release` | Lease | — | Termina la sesión. |
| `GET` | `/resource/status` | — | No | Estado y disponibilidad del laboratorio. |
| `POST` | `/inclinar` | Lease | Sí | Inclina la rampa (asincrónico). |
| `GET` | `/iniciar` | Lease | Sí | Ejecuta el experimento (asincrónico). |
| `GET` | `/reiniciar` | Lease | Sí | Lleva la rampa a 0° (asincrónico). |
| `GET` | `/estado-base` | Lease | Sí | Avance de la operación en curso. |
| `GET` | `/grafica-sensores` | Lease | Sí | Gráfico de los sensores de barrera. |
| `GET` | `/resultados/grafica-aceleracion` | Lease | Sí | Gráfico de aceleración. |
| `GET` | `/resultados/grafica-velocidad` | Lease | Sí | Gráfico de velocidad. |
| `GET` | `/resultados/grafica-espacio` | Lease | Sí | Gráfico de posición. |
| `GET` | `/camera?t=` | Stream token | No | Video en vivo. |
| `POST` | `/admin/resource/force-release` | JWT admin | — | Libera el laboratorio o reintenta el reset. |
| `GET` | `/admin/resource/history` | JWT admin | — | Historial de sesiones. |
| `GET` | `/healthz` | — | — | Salud del servicio. |

---

## 5. Login

### `POST /`

Emite un JWT para un usuario registrado. **No** reserva el laboratorio.

**Cuerpo** (JSON): `{"username": "<DNI>"}`. El DNI puede ir como texto o como número; se busca en la columna `dni` de `usuarios`.

| Código | Cuerpo | Cuándo |
|---|---|---|
| `200` | `{"token": "<jwt>"}` | El usuario existe. |
| `401` | `{"msg": "Credenciales Incorrectas", "code": "E00"}` | No existe. |

> El backend no verifica contraseña: confía en que el frontend ya validó la sesión contra el sitio PHP. Es una deuda conocida (ver [`technical.md` §12.2](technical.md#122-seguridad)).

**Errores del JWT**, en cualquier endpoint que lo requiera (todos con código `401`):

| Cuerpo | Causa |
|---|---|
| `{"msg": "No tienes permiso para acceder a esta url", "code": "F00"}` | Falta el header `Authorization`. |
| `{"msg": "Ya no puedes acceder a esta url", "code": "F01"}` | JWT vencido. |
| `{"msg": "Credenciales inválidas", "code": "F02"}` | JWT mal formado o con firma inválida. |

---

## 6. Lease

### `POST /resource/acquire`

**Credencial:** JWT.

Pide el laboratorio. Si el mismo usuario ya tiene un lease vigente, recibe **el mismo** (mismos tokens, tiempo restante actual): así se recupera la sesión tras recargar la página. Dos pestañas del mismo usuario comparten la sesión.

```json
{
  "lease_token": "q3V0…",
  "stream_token": "Zk9m…",
  "expires_in": 900,
  "heartbeat_every": 20,
  "heartbeat_timeout": 75
}
```

| Código | Cuerpo | Cuándo |
|---|---|---|
| `200` | Lo de arriba. En una recuperación, `expires_in` es menor a 900. | Lease emitido o recuperado. |
| `423` | `{"error": "resource_busy", "available_in_seconds": 642}` + header `Retry-After` | Lo usa otra persona (segundos hasta su límite) o se está reseteando (`10`, estimación). |
| `503` | `{"error": "resource_fault"}` | El hardware no pudo volver a un estado seguro. Requiere un administrador. |

### `POST /resource/heartbeat`

**Credencial:** `X-Lease-Token`.

| Código | Cuerpo |
|---|---|
| `200` | `{"seconds_remaining": 583}`. Siempre decrece: el heartbeat no extiende la sesión. |
| `401` | `{"error": "lease_invalid", "reason": "<motivo>"}` |

### `POST /resource/release`

Termina la sesión. Responde de inmediato; el reset del prototipo continúa en segundo plano.

El token se toma, en este orden, de:
1. el header `X-Lease-Token`;
2. el cuerpo JSON `{"lease_token": "..."}`, con cualquier `Content-Type` (incluido `text/plain`, que es lo que envía `sendBeacon`);
3. el campo de formulario `lease_token`.

| Código | Cuerpo |
|---|---|
| `200` | `{"status": "released"}` |
| `401` | `{"error": "lease_invalid", "reason": "<motivo>"}`. Si el lease ya había vencido informa ese motivo; el reset se dispara igual. |

### `GET /resource/status`

Sin credencial. Nunca revela quién usa el laboratorio.

```json
{"state": "LOCKED", "available": false, "available_in_seconds": 642}
```

| `state` | Significado | `available` | `available_in_seconds` |
|---|---|---|---|
| `FREE` | Libre. | `true` | `0` |
| `LOCKED` | En uso. | `false` | Hasta el límite de la sesión actual (cota superior: puede liberarse antes). |
| `RESETTING` | Volviendo a estado seguro tras una sesión. | `false` | `10` (estimación) |
| `FAULT` | El reset falló; requiere un administrador. | `false` | `null` |

---

## 7. Base: comandos y estado

Los tres comandos son **asincrónicos**. Un movimiento de la rampa tarda unos 2 s por grado (hasta ~30 s), así que el servidor:

1. verifica que la base esté lista,
2. publica el comando y responde `202`,
3. sigue el movimiento por su cuenta, consultando a la base cada 1 s,
4. guarda el estado, que el cliente lee en `GET /estado-base`.

Mientras una operación está en curso, **cualquier otro comando o gráfico responde `409 E04`**.

### `POST /inclinar`

**Credencial:** `X-Lease-Token`. **Cuerpo** (formulario): `angulo`, número entre 0 y 15 (si se omite, 0).

Termina cuando la base informa `Base lista`.

### `GET /iniciar`

**Credencial:** `X-Lease-Token`.

Suelta el móvil. Al terminar el experimento la rampa vuelve sola a 0°; la operación termina cuando la base informa `Exp Reiniciado`. A partir de ahí los gráficos tienen los datos nuevos.

### `GET /reiniciar`

**Credencial:** `X-Lease-Token`.

Lleva la rampa a 0°. Termina cuando la base informa `Exp Reiniciado`.

### Respuestas de los tres comandos

| Código | Cuerpo | Cuándo |
|---|---|---|
| `202` | Estado de la operación (mismo formato que `/estado-base`). | Comando enviado; la base empieza a moverse. |
| `400` | `{"msg": "Ángulo Inválido", "code": "E02"}` | Solo `/inclinar`: fuera de 0 a 15, o no numérico. |
| `400` | `{"msg": "La base no está lista", "code": "E01"}` | La base estaba ocupada (por ejemplo, terminando un movimiento). |
| `409` | `{"msg": "Hay una operación en curso", "code": "E04"}` | Todavía se está ejecutando el comando anterior. |
| `401` | `{"error": "lease_invalid", "reason": "<motivo>"}` | Lease inválido o terminado. |

### `GET /estado-base`

**Credencial:** `X-Lease-Token`.

Devuelve lo último que el servidor sabe de la operación. **No consulta a la base**: se puede llamar cada 1 s sin afectar al prototipo.

Con una operación en la sesión:

```json
{
  "operacion": "inclinar",
  "resultado": "en_curso",
  "fase": "Posicionando base",
  "fase_hace_s": 0.4,
  "desde": 0.0,
  "hasta": 10.0,
  "angulo_estimado": 4.6,
  "progreso": 0.4,
  "transcurrido_s": 9.2,
  "estimado_s": 23.0,
  "restante_s": 13.8,
  "demorado": false,
  "mensaje": null
}
```

Sin operaciones en esta sesión:

```json
{"operacion": null, "resultado": null, "fase": null, "fase_hace_s": null, "angulo_estimado": 0.0, "mensaje": null}
```

| Campo | Tipo | Significado |
|---|---|---|
| `operacion` | `string \| null` | `inclinar`, `iniciar` o `reiniciar`. `null` si en esta sesión no hubo ninguna. Una sesión nueva no ve las operaciones de la anterior. |
| `resultado` | `string \| null` | Ver la tabla siguiente. |
| `fase` | `string \| null` | Último estado que informó la base. Es un **dato real**: `Posicionando base`, `Base lista`, `Iniciando Exp...`, `Exp Terminado`, `Reiniciando Exp`, `Exp Reiniciado`. |
| `fase_hace_s` | `number \| null` | Antigüedad de `fase`, en segundos. |
| `desde` | `number \| null` | Ángulo de partida. `null` si se desconoce (tras un `timeout` o una cancelación). |
| `hasta` | `number` | Ángulo de destino (0 en `iniciar` y `reiniciar`). |
| `angulo_estimado` | `number \| null` | Ángulo **estimado** de la rampa. Ver la nota de abajo. |
| `progreso` | `number` | De 0 a 1. Se detiene en **0,95** hasta que la base confirma; recién ahí pasa a 1. |
| `transcurrido_s` | `number` | Segundos desde que se envió el comando. |
| `estimado_s` | `number` | Duración estimada total. |
| `restante_s` | `number` | `estimado_s − transcurrido_s` (mínimo 0). Es 0 cuando la operación terminó. |
| `demorado` | `boolean` | `true` si sigue en curso y ya superó `estimado_s`. Sugerencia: mostrar «tardando más de lo esperado». |
| `mensaje` | `string \| null` | Texto para el usuario cuando `resultado` es `timeout`, `cancelada` o `error`. |

| `resultado` | Significado | Qué hacer |
|---|---|---|
| `en_curso` | La base se está moviendo. | Seguir consultando cada 1 s. |
| `completada` | La base confirmó el estado final. | Habilitar el siguiente paso. |
| `timeout` | La base no confirmó dentro del límite (estimado × 1,5 + 10 s). | Mostrar `mensaje`. Se puede volver a intentar; si la base sigue ocupada se recibe `400 E01`. |
| `cancelada` | La sesión terminó durante la operación. | El próximo request recibirá `401`. |
| `error` | Falló la comunicación con la base. | Mostrar `mensaje` y reintentar. |

> **El ángulo es una estimación.** El firmware no informa el ángulo real de la rampa. `angulo_estimado`, `progreso` y `restante_s` se calculan con el tiempo transcurrido y una velocidad de ~2 s por grado (`BASE_SEGUNDOS_POR_GRADO`). Solo `fase` y `resultado` reflejan lo que informó la base. Conviene presentarlo como «≈ 4,6°».

---

## 8. Resultados

### `GET /grafica-sensores`, `GET /resultados/grafica-aceleracion`, `GET /resultados/grafica-velocidad`, `GET /resultados/grafica-espacio`

**Credencial:** `X-Lease-Token`.

| Gráfico | Contenido |
|---|---|
| `/grafica-sensores` | Posición de los sensores de barrera vs. tiempo, con interpolación. |
| `/resultados/grafica-aceleracion` | Aceleración medida, valor teórico g·sen(θ) y promedio. |
| `/resultados/grafica-velocidad` | Velocidad integrada. |
| `/resultados/grafica-espacio` | Posición integrada. |

| Código | Cuerpo | Cuándo |
|---|---|---|
| `200` | `image/png` | — |
| `409` | `{"msg": "Hay una operación en curso", "code": "E04"}` | La base se está moviendo. |
| `500` | — | Todavía no hay mediciones (antes del primer experimento desde que arrancó el servidor). |
| `401` | `{"error": "lease_invalid", "reason": "<motivo>"}` | Lease inválido o terminado. |

- Como requieren el header `X-Lease-Token`, **no se pueden usar directamente en un `<img src>`**: hay que pedirlos con `fetch` y mostrar el resultado con `URL.createObjectURL(blob)` (ver [13.2](#132-javascript)).
- Los gráficos muestran **el último experimento realizado en el laboratorio**. No se guardan en el servidor: descargarlos antes de liberar la sesión.

---

## 9. Cámara

### `GET /camera?t=<stream_token>`

**Credencial:** stream token en la URL. Se puede usar directamente como `<img src>`.

| Código | Cuerpo | Cuándo |
|---|---|---|
| `200` | `multipart/x-mixed-replace; boundary=frame`, partes `image/webp` de 400×350 px a ~30 fps. | — |
| `401` | `{"error": "lease_invalid", "reason": "<motivo>"}` | Falta el ticket, es inválido, es el lease token, o el lease terminó. |

- El stream se corta solo cuando termina la sesión.
- Recargar la página o abrir dos streams a la vez es seguro: el servidor comparte un único lector de la cámara.
- El video **no** cuenta como señal de vida.

---

## 10. Administración

Requieren el JWT de un usuario cuya `clase` en la tabla `usuarios` es `Administrador`. Se consulta en cada llamada: un cambio de clase vale al instante.

### `POST /admin/resource/force-release`

| Situación | Efecto | Respuesta |
|---|---|---|
| Sesión activa | La termina (`reason = forced`) y resetea el prototipo. | `200 {"status": "forced"}` |
| `FAULT` | Fuerza un nuevo intento de reset. | `200 {"status": "forced"}` |
| `FREE` o `RESETTING` | Nada. | `200 {"status": "noop"}` |
| Sin clase `Administrador` | — | `403 {"error": "forbidden"}` |

### `GET /admin/resource/history?limit=50`

Sesiones de la más reciente a la más antigua. `limit` entre 1 y 500 (default 50).

```json
{
  "items": [{
    "lease_id": "8f0c2c3e-6a1b-4e0e-9a51-0c7f5d2a9e11",
    "username": "40722571",
    "acquired_at": "2026-10-05T14:02:11.120394+00:00",
    "ended_at": "2026-10-05T14:13:40.551203+00:00",
    "end_reason": "released",
    "safe_state_ok": true,
    "safe_state_ms": 3120,
    "persisted": true
  }],
  "pending_in_memory": 0,
  "dropped": 0
}
```

| Campo | Significado |
|---|---|
| `end_reason` | `released`, `expired`, `heartbeat_timeout`, `forced`, `server_shutdown`, `server_restart`, o `null` si la sesión sigue abierta. |
| `safe_state_ok` / `safe_state_ms` | Resultado y duración del último reset de esa sesión. |
| `persisted` | `false` si el registro todavía está solo en memoria (la base de datos no respondió). |
| `pending_in_memory`, `dropped` | Registros sin escribir y registros descartados por falta de memoria. |

| Código | Cuerpo | Cuándo |
|---|---|---|
| `403` | `{"error": "forbidden"}` | Sin clase `Administrador`. |
| `404` | `{"error": "history_disabled"}` | El historial no está configurado. |
| `503` | `{"error": "history_unavailable", "pending_in_memory": 2}` | La base de datos no responde. |

---

## 11. Salud

### `GET /healthz`

Sin credencial. Pensado para monitoreo.

```json
{"status": "ok", "lease_state": "LOCKED", "history": {"pending": 0, "dropped": 0}}
```

| Código | Cuándo |
|---|---|
| `200` | El servicio opera (`FREE`, `LOCKED` o `RESETTING`). |
| `503` | `"status": "fault"`: el hardware quedó en `FAULT`. |

`history` es `null` si el historial no está configurado.

---

## 12. Errores

### 12.1 Catálogo

| HTTP | Identificador | Significado |
|---|---|---|
| `400` | `E01` | La base no está lista. |
| `400` | `E02` | Ángulo inválido. |
| `401` | `E00` | Usuario inexistente en el login. |
| `401` | `F00` · `F01` · `F02` | JWT ausente · vencido · inválido. |
| `401` | `lease_invalid` + `reason` | Lease ausente, inválido o terminado. |
| `403` | `forbidden` | Se requiere un administrador. |
| `404` | `history_disabled` | Historial no configurado. |
| `409` | `E04` | Hay una operación de la base en curso. |
| `423` | `resource_busy` | Laboratorio ocupado o reseteando. Incluye `Retry-After`. |
| `500` | — | Gráfico sin mediciones, o error interno. |
| `503` | `resource_fault` | Hardware en falla. |
| `503` | `history_unavailable` | No se pudo leer el historial. |

### 12.2 `401` en los endpoints protegidos por lease

```json
{"error": "lease_invalid", "reason": "heartbeat_timeout"}
```

Se responde también si la sesión terminó **mientras el pedido esperaba** el hardware: el comando no llega a ejecutarse.

### 12.3 Valores de `reason`

| `reason` | Causa | Mensaje sugerido |
|---|---|---|
| `released` | El usuario terminó la sesión. | Finalizaste la sesión. |
| `expired` | Se cumplieron los 15 min. | Se terminó el tiempo de la sesión. |
| `heartbeat_timeout` | 75 s sin señales de vida. | La sesión se cerró por inactividad o pérdida de conexión. |
| `forced` | Un administrador terminó la sesión. | Un administrador finalizó la sesión. |
| `server_shutdown` | El servidor se reinició con la sesión activa. | El laboratorio se reinició. Volvé a ingresar. |
| `unknown` | Token desconocido (falta, está mal, o es de una sesión anterior a la última). | La sesión no es válida. Volvé a ingresar. |

---

## 13. Ejemplos

### 13.1 curl

```bash
BASE=https://labremotos.fica.unsl.edu.ar/raspi
JWT=$(curl -s -X POST $BASE/ -H 'Content-Type: application/json' -d '{"username":"40722571"}' | jq -r .token)
GRANT=$(curl -s -X POST $BASE/resource/acquire -H "Authorization: Bearer $JWT")
TOKEN=$(echo "$GRANT" | jq -r .lease_token)

curl -s -X POST $BASE/inclinar -H "X-Lease-Token: $TOKEN" -d angulo=10      # 202
curl -s $BASE/estado-base -H "X-Lease-Token: $TOKEN"                          # repetir hasta resultado != en_curso
curl -s $BASE/iniciar -H "X-Lease-Token: $TOKEN"                              # 202
curl -s $BASE/estado-base -H "X-Lease-Token: $TOKEN"
curl -s $BASE/resultados/grafica-aceleracion -H "X-Lease-Token: $TOKEN" -o aceleracion.png
curl -s -X POST $BASE/resource/heartbeat -H "X-Lease-Token: $TOKEN"
curl -s -X POST $BASE/resource/release -H 'Content-Type: text/plain' -d "{\"lease_token\":\"$TOKEN\"}"
curl -s $BASE/resource/status
curl -si $BASE/healthz
```

### 13.2 JavaScript

```js
const BASE = "https://labremotos.fica.unsl.edu.ar/raspi/";
const lease = () => ({ "X-Lease-Token": sessionStorage.getItem("lease_token") });

// Comando + seguimiento hasta que la base termine.
async function inclinar(angulo, onProgress) {
  const r = await fetch(BASE + "inclinar", {
    method: "POST",
    headers: lease(),
    body: new URLSearchParams({ angulo }),       // formulario, no JSON
  });
  if (r.status !== 202) throw await r.json();     // E01, E02, E04 o 401
  return seguir(onProgress);
}

async function seguir(onProgress) {
  for (;;) {
    const estado = await (await fetch(BASE + "estado-base", { headers: lease() })).json();
    onProgress(estado);                           // fase, progreso, angulo_estimado, demorado…
    if (estado.resultado !== "en_curso") return estado;
    await new Promise((ok) => setTimeout(ok, 1000));
  }
}

// Gráfico: requiere header, así que no sirve <img src> directo.
async function grafico(ruta) {
  const r = await fetch(BASE + ruta, { headers: lease() });
  if (!r.ok) throw r;
  return URL.createObjectURL(await r.blob());
}

// Cámara: el stream token sí va en la URL.
img.src = BASE + "camera?t=" + encodeURIComponent(streamToken);

// Liberar al cerrar la pestaña.
addEventListener("pagehide", () => {
  navigator.sendBeacon(
    BASE + "resource/release",
    JSON.stringify({ lease_token: sessionStorage.getItem("lease_token") }),
  );
});
```

---

## 14. Cambios respecto de la API anterior

| Antes | Ahora |
|---|---|
| El JWT del login era también el lock del laboratorio; el login respondía «Laboratorio ocupado». | El login solo identifica. El laboratorio se pide con `POST /resource/acquire` y se mantiene con heartbeat. |
| Comandos y gráficos con `Authorization: Bearer <jwt>`. | Con `X-Lease-Token`. Un JWT ya no alcanza. |
| `GET /camera` sin credencial. | `GET /camera?t=<stream_token>`. |
| `POST /inclinar`, `GET /iniciar`, `GET /reiniciar` esperaban el movimiento y respondían `200`, o `504 E03` a los 10 s. | Responden `202` enseguida y el avance se consulta en `GET /estado-base`. `E03` ya no existe. Nuevo `409 E04` si hay otra operación en curso. |
| `400 E01` «Error al enviar comando». | `400 E01` «La base no está lista». |
| `/verificar_token`, `/verificar_estado`, `/change-state`, `/hard-reset`, `/refresh`, `/logout`. | Eliminados. Sus funciones las cubren `/resource/*` y `/admin/resource/force-release`. |
