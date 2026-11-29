import os
import tempfile
from datetime import timedelta

from decouple import Csv, config
from flask import Flask, jsonify, request
from flask_cors import CORS
from flask_jwt_extended import create_access_token, JWTManager
from flask_sqlalchemy import SQLAlchemy

import LabRem as LR
from identity import UsuariosDirectory
from hardware.labrem_driver import LabRemDriver
from hardware.operations import OperationRunner
from hardware.routes import create_hardware_blueprint
from lease.logging_config import configure_logging
from lease.settings import LeaseSettings
from lease.sql_history import build_sql_history
from lease.wiring import setup_resource

###################### Configuracion ######################
configure_logging(config("LOG_LEVEL", default="INFO"), config("LOG_FORMAT", default="json"))
lease_settings = LeaseSettings.from_env()

app = Flask(__name__)
# En producción frontend y API comparten dominio (proxy de Apache): CORS_ORIGINS puede
# restringirse o dejarse vacío. El default "*" mantiene el desarrollo local funcionando.
# Retry-After (423 de /resource/acquire) no es un header "simple": sin exponerlo, un
# cliente de otro origen no puede leerlo.
CORS(
    app,
    origins=config("CORS_ORIGINS", default="*", cast=Csv()),
    expose_headers=["Retry-After"],
)
app.config["JWT_SECRET_KEY"] = config("JWT_KEY")
app.config["JWT_ACCESS_TOKEN_EXPIRES"] = timedelta(seconds=lease_settings.jwt_lifetime)
app.config['SQLALCHEMY_DATABASE_URI'] = config("DATABASE_URI")
jwt = JWTManager(app)

###################### Base de datos ######################
# `usuarios` es del sistema de gestión de usuarios (ajeno, en producción): solo se lee.
# `lease_history` es la única tabla propia (ver migrations/001_lease.sql).
# El servidor nunca crea ni modifica tablas.
db = SQLAlchemy(app)
directory = UsuariosDirectory(db)
LeaseHistory, lease_history_store = build_sql_history(db, app)

###################### Callbacks ######################
@jwt.unauthorized_loader
def callback(str):
    return (jsonify(msg="No tienes permiso para acceder a esta url", code="F00"), 401)

@jwt.expired_token_loader
def callback(jwt_header, jwt_payload):
    return (jsonify(msg="Ya no puedes acceder a esta url", code="F01"), 401)

@jwt.invalid_token_loader
def callback(str):
    return (jsonify(msg = "Credenciales inválidas", code="F02"), 401)

###################### Login (identidad) ######################
# El JWT solo identifica al usuario. El acceso al hardware lo controla el lease:
# POST /resource/acquire (ver lease/flask_api.py). No hay logout ni lista de JWT
# revocados: el permiso real (lease token) se revoca en memoria al terminar la sesión.
@app.route("/", methods = ["POST"])
def index():
    data = request.get_json(silent=True) or {}
    identity = directory.lookup(data.get("username"))
    if identity:
        # El subject del JWT debe ser texto (PyJWT 2.10+): el DNI se normaliza a str.
        return jsonify(token=create_access_token(identity=identity.username))
    return (jsonify(msg = "Credenciales Incorrectas", code="E00"), 401)

###################### Lease + hardware ######################
LR.conectar()
# El estado del lease vive en memoria: un solo proceso. LEASE_LOCK_FILE vacío desactiva el guard.
setup_resource(
    app, LabRemDriver(LR), lease_settings, is_admin=directory.is_admin, history_store=lease_history_store,
    process_lock_path=config(
        "LEASE_LOCK_FILE", default=os.path.join(tempfile.gettempdir(), "labrem-lease.lock")
    ),
)
# El firmware no informa el ángulo: el avance se estima con tiempos medidos en el prototipo
# (unos 4,5 s fijos + 1 s por grado, al subir y al bajar).
operations = OperationRunner(
    LR,
    segundos_por_grado=config("BASE_SEGUNDOS_POR_GRADO", default=1.0, cast=float),
    margen_s=config("BASE_MARGEN_S", default=4.5, cast=float),
    poll=config("BASE_POLL_S", default=1.0, cast=float),
)
# /healthz responde 503 si se pierde la conexión con el broker MQTT.
app.extensions.setdefault("health_checks", {})["mqtt"] = LR.mqttConectado
app.register_blueprint(create_hardware_blueprint(LR, operations=operations))

if __name__ == '__main__':
    app.run(host='10.150.0.102', port=80)
    # app.run(debug=True)
