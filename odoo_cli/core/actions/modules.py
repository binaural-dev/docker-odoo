"""Module-level update / init / sync / pw actions.

These were the last big function bodies left in ``./odoo`` after
commits 1-6. They share a common shape:

  * A "single shot" function that does the actual work for one
    instance/database combo (``bash_update_modules``,
    ``reset_password``).
  * An "orchestration" function that handles the multi-database
    fan-out / prompt resolution / failure summary
    (``update``).

The orchestration lives in :func:`update` so that the dispatch
(``./odoo update`` → either one DB or all DBs) stays next to the
single-shot function that does the heavy lifting. The CLI's
``main()`` will call :func:`update` after prompting for
``instance``/``dbname``/``modules``; the prompt logic is in
:mod:`odoo_cli.core.prompts`.
"""

from __future__ import annotations

import os
import subprocess
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from odoo_cli.core.runner import Runner


# ============================================================
# Module update (single shot + orchestration)
# ============================================================


def bash_update_modules(
    runner: "Runner",
    config: dict,
    instance: str,
    dbname: str,
    modules: str = "all",
    force_all: bool = False,
) -> int:
    """Update Odoo modules in an instance (single database).

    Two different code paths, on purpose:

    * ``modules == "all"`` → ``click-odoo-update``. It only touches
      addons whose file hash changed since the last update, instead of
      literally reprocessing every installed module (which is what
      ``odoo -u all`` always does, regardless of whether anything
      changed). ``force_all=True`` (the ``-f``/``--force`` CLI flag)
      forces a complete upgrade via click-odoo-update's own
      ``--update-all``.
    * a specific module name → straight through ``odoo -u <modulo>``.
      That's already a deliberate, targeted operation, so there is
      nothing to optimise away.

    Returns the process returncode; the caller interprets it (the
    ``update`` orchestration collects failures across databases).

    Note on ``--user root``: only the click-odoo-update path runs as
    root, matching the behaviour this command was verified with in
    production. The ``odoo -u`` path keeps running as the image's
    default user, which is how it has been working since the actions
    were extracted out of ``./odoo``. Neither is changed here.
    """
    runner.info(
        f"\n=== 🆙 ACTUALIZANDO MÓDULOS EN: {instance.upper()} "
        f"(DB: {dbname}) ===\n"
    )
    from odoo_cli.core.actions.lifecycle import COMPOSE_FILE

    container = f"odoo-{instance}"
    if modules == "all":
        cmd = [
            "docker", "compose", "-f", COMPOSE_FILE, "exec", "-T",
            "--user", "root", container,
            "click-odoo-update", "--if-exists",
        ]
        if force_all:
            cmd.append("--update-all")
        cmd += ["-d", dbname]
    else:
        cmd = [
            "docker", "compose", "-f", COMPOSE_FILE, "exec", "-T", container, "odoo",
            "--stop-after-init", "--http-port", "9999", "--workers=0",
            "-u", modules, "-d", dbname,
        ]
    runner.info(" ".join(cmd))
    return subprocess.run(cmd).returncode


def update(
    runner: "Runner",
    config: dict,
    instance: str,
    dbname: str,
    modules: str = "all",
    force_all: bool = False,
) -> None:
    """Update Odoo modules, fanning out to every database when ``dbname=='all'``.

    With ``dbname == "all"`` (case-insensitive), iterates over the
    databases of ``instance`` and runs :func:`bash_update_modules`
    for each. A non-zero returncode on any database is collected;
    the final report is printed via the runner and the process
    exits 1 if any database failed.

    With a specific ``dbname``, delegates straight to
    :func:`bash_update_modules`.

    Databases without an Odoo schema are never updated (skipped in the
    fan-out, refused when named): Odoo would initialize itself inside them.
    """
    from odoo_cli.core.instance import is_odoo_database

    if dbname.strip().lower() == "all":
        from odoo_cli.core.instance import get_databases

        databases = get_databases(config, instance)
        if not databases:
            runner.error(
                "No se encontraron bases de datos para actualizar."
            )
            sys.exit(1)

        foreign = [db for db in databases if is_odoo_database(config, instance, db) is False]
        if foreign:
            runner.warn(
                "\n⚠️  Se saltean (no son bases de Odoo, actualizarlas instalaría "
                "Odoo adentro): " + ", ".join(foreign)
            )
        databases = [db for db in databases if db not in foreign]

        failures: list[tuple[str, int]] = []
        for db_name in databases:
            result = bash_update_modules(
                runner, config, instance, db_name, modules, force_all=force_all
            )
            if result != 0:
                failures.append((db_name, result))

        if failures:
            runner.error(
                "\n❌ Algunas bases fallaron durante la actualización:"
            )
            for db_name, code in failures:
                runner.error(f"  - {db_name} (exit code: {code})")
            sys.exit(1)
    else:
        if is_odoo_database(config, instance, dbname) is False:
            runner.error(
                f"\n❌ '{dbname}' no es una base de Odoo (no tiene "
                f"ir_module_module). Actualizarla instalaría Odoo adentro, al "
                f"lado de las tablas de la otra aplicación: no se toca. Si es "
                f"otra base, elegila con './odoo update {instance}'."
            )
            sys.exit(1)
        bash_update_modules(
            runner, config, instance, dbname, modules, force_all=force_all
        )


# ============================================================
# Password reset
# ============================================================


def reset_password(
    runner: "Runner",
    config: dict,
    instance: str,
    dbname: str,
    login: str,
    password: str,
) -> None:
    """Reset a user's password in the given database.

    The function does three things in order:

      1. Verify the target database exists in the container (without
         this check, ``psql`` fails cryptically and the user has no
         way to know whether the password was reset).
      2. Verify the login exists in ``res_users`` (case-sensitive).
         If the exact login is missing, fall back to a
         case-insensitive search and suggest the right casing.
      3. Run the ``UPDATE res_users SET password = ...`` SQL and
         verify the row was actually updated (so we can detect a
         race with another process that deletes the user between
         our SELECT and our UPDATE).
    """
    from generators.config_loader import (
    resolve_db_config, get_db_host, get_db_internal_port,
    resolve_instance_db_creds,
)
    from generators.pw_helpers import _check_db_exists
    from odoo_cli.core.actions.lifecycle import COMPOSE_FILE

    runner.info(
        f"\n=== 🔑 RESTABLECIENDO CONTRASEÑA EN: {instance.upper()} "
        f"(Usuario: {login}) ===\n"
    )
    inst_conf = config["instances"][instance]
    db_conf = resolve_db_config(inst_conf, config)
    db_host = get_db_host(inst_conf["database"], db_conf)
    # Rol dedicado de la instancia si lo tiene: tras ./odoo provision-role
    # el rol compartido del servicio pierde CONNECT sobre sus bases.
    db_user, db_password = resolve_instance_db_creds(inst_conf, db_conf)
    db_port = get_db_internal_port(db_conf)
    container = f"odoo-{instance}"

    # Validar que la DB exista en el contenedor antes de tocar res_users.
    # Sin esto, psql falla con 'database does not exist' y el usuario
    # no se da cuenta si el returncode no se chequea (o el script termina
    # con error confuso).
    existe, disponibles = _check_db_exists(
        container, db_host, db_user, db_port, db_password, dbname, COMPOSE_FILE,
    )
    if not existe:
        bases_str = ", ".join(disponibles) if disponibles else "(no se pudo listar)"
        runner.error(
            f"\n✗ La base de datos '{dbname}' no existe en la instancia '{instance}'."
            f"\nBases disponibles en '{instance}': {bases_str}\n"
        )
        sys.exit(1)

    # Validar el login antes de tocar nada: SELECT case-insensitive para
    # detectar typos de mayúsculas (login en Odoo es case-sensitive). Si
    # hay match exacto, ok. Si solo hay case-insensitive, sugerimos el
    # case correcto. Si no hay match, listamos los logins disponibles.
    runner.info(f"\n→ Verificando que el usuario '{login}' exista...")
    safe_login_lit = "'{}'".format(login.replace("'", "''"))
    check_sql = (
        f"SELECT id, login, active FROM res_users "
        f"WHERE login = {safe_login_lit};"
    )
    check_proc = subprocess.run(
        ["docker", "compose", "-f", COMPOSE_FILE, "exec", "-T", container, "psql", "--host", db_host, "--port", str(db_port),
         "-U", db_user, "-d", dbname, "-tAF", "|", "-c", check_sql],
        env={**os.environ, "PGPASSWORD": db_password},
        capture_output=True,
        text=True,
    )
    if check_proc.returncode != 0:
        runner.error(f"\n✗ Error verificando usuario (código {check_proc.returncode}).\n")
        sys.exit(check_proc.returncode)
    if not check_proc.stdout.strip():
        # Login no existe exacto. Buscar case-insensitive para sugerir el
        # case correcto. No listamos TODOS los logins porque eso expone
        # usuarios reales del cliente (emails, etc.) que el script no
        # deberia mencionar.
        suggest_sql = (
            f"SELECT login FROM res_users "
            f"WHERE LOWER(login) = LOWER({safe_login_lit}) LIMIT 1;"
        )
        suggest_proc = subprocess.run(
            ["docker", "compose", "-f", COMPOSE_FILE, "exec", "-T", container, "psql", "--host", db_host, "--port", str(db_port),
             "-U", db_user, "-d", dbname, "-tAF", "", "-c", suggest_sql],
            env={**os.environ, "PGPASSWORD": db_password},
            capture_output=True,
            text=True,
        )
        exact_ci = (suggest_proc.stdout or "").strip()
        runner.error(
            f"\n✗ El usuario '{login}' no existe en esta base de datos."
        )
        if exact_ci and exact_ci != login:
            runner.warn(
                f"  → ¿Quisiste decir '{exact_ci}'? (el login es case-sensitive)"
            )
        else:
            runner.info(
                f"  Verificá los logins con: docker compose -f {COMPOSE_FILE} exec {container} "
                f"psql -U {db_user} -d {dbname} -c \"SELECT login FROM res_users;\""
            )
        runner.error(
            f"\n  Volvé a correr el comando con el login correcto. "
            f"Ej: ./odoo pw {instance} -d {dbname} -l <login> -p <password>\n"
        )
        sys.exit(1)

    safe_pw = "'{}'".format(password.replace("'", "''"))
    runner.info(
        f"\n→ Restableciendo contraseña para el usuario '{login}' "
        f"en la base de datos '{dbname}'..."
    )
    sql = f"update res_users set password = {safe_pw} where login = {safe_login_lit};"
    proc = subprocess.run(
        ["docker", "compose", "-f", COMPOSE_FILE, "exec", "-T", container, "psql", "--host", db_host, "--port", str(db_port),
         "-U", db_user, "-d", dbname, "-c", sql],
        env={**os.environ, "PGPASSWORD": db_password},
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        runner.error(
            f"\n✗ Error ejecutando psql (código {proc.returncode}). "
            f"Contraseña NO actualizada.\n"
        )
        sys.exit(proc.returncode)
    if "UPDATE 0" in (proc.stdout or ""):
        # Caso raro: el login existia al validar pero desapareció entre el
        # SELECT y el UPDATE (probable carrera con otro proceso). Reportar
        # para no mentir.
        runner.error(
            f"\n✗ El UPDATE no afectó filas (carrera con otro proceso?)."
            f"\n  Contraseña NO actualizada.\n"
        )
        sys.exit(1)
    runner.info("✅ Contraseña actualizada.\n")


__all__ = [
    "bash_update_modules",
    "reset_password",
    "update",
]
