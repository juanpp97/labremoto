    -- Migración 001: historial de leases.
    -- Ejecutar en la base de producción (gestionUsuarios) ANTES de desplegar el servidor nuevo.
    --
    -- Solo CREA una tabla nueva, propia del laboratorio. No modifica ninguna tabla existente:
    --   - `usuarios` es del sistema de gestión de usuarios; el servidor solo la lee (dni, clase).
    --   - `token_blocklist` es del servidor anterior; el servidor nuevo no la usa.
    -- Los administradores son los usuarios con clase = 'Administrador' (no hace falta columna nueva).
    --
    -- Si la tabla no existe, el servidor funciona igual: el historial queda solo en memoria.

    CREATE TABLE IF NOT EXISTS lease_history (
        lease_id      CHAR(36)    NOT NULL,
        username      VARCHAR(80) NOT NULL,  -- DNI
        acquired_at   DATETIME    NOT NULL,  -- UTC
        ended_at      DATETIME    NULL,      -- UTC
        end_reason    VARCHAR(20) NULL,      -- expired | heartbeat_timeout | released | forced | server_shutdown | server_restart
        safe_state_ok TINYINT(1)  NULL,
        safe_state_ms INT         NULL,
        PRIMARY KEY (lease_id),
        INDEX idx_lease_history_acquired_at (acquired_at)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
