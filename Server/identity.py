"""Identidad de los usuarios: quién es y si es administrador.

Hoy se lee la tabla `usuarios` del sistema de gestión de usuarios, que es AJENA y está en
producción: este módulo solo la LEE. No agrega columnas, no escribe y no la crea; el
modelo declara únicamente las columnas que usa.

Es el único punto que conoce esa tabla. Cuando la identidad pase a un sistema externo
(sistema unificado de CONFEDI), se reemplaza este módulo por otro con la misma interfaz
(`lookup(dni) -> Identity | None`) y el resto del servidor no cambia.
"""
import logging
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger("identity")

ADMIN_CLASE = "Administrador"


@dataclass(frozen=True)
class Identity:
    username: str  # DNI
    is_admin: bool


class UsuariosDirectory:
    """Consulta de solo lectura sobre `usuarios` (dni, clase)."""

    def __init__(self, db, admin_clase: str = ADMIN_CLASE):
        class Usuario(db.Model):
            __tablename__ = "usuarios"
            id = db.Column(db.Integer, primary_key=True)
            dni = db.Column(db.String(10))
            clase = db.Column(db.String(80))

        self.model = Usuario
        self._admin_clase = admin_clase

    def lookup(self, dni) -> Optional[Identity]:
        """La identidad del DNI, o None si no existe. Propaga errores de la base."""
        if dni is None or str(dni).strip() == "":
            return None
        dni = str(dni).strip()
        user = self.model.query.filter_by(dni=dni).first()
        if user is None:
            return None
        return Identity(username=dni, is_admin=user.clase == self._admin_clase)

    def is_admin(self, dni) -> bool:
        """Para el lease: ante un error de la base, se niega (nunca concede por falla)."""
        try:
            identity = self.lookup(dni)
        except Exception:
            logger.exception("no se pudo consultar la clase del usuario")
            return False
        return bool(identity and identity.is_admin)
