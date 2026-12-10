"""``./odoo db-access``: read-only Postgres access to an instance's databases.

For BI tools and reports run by the client from its own network. The role
(``read_only_user``/``read_only_password`` at the instance root of
instances.json) can SELECT every table of the databases matching the
instance's ``db_filter``, except the ones that hold secrets: password hashes,
API keys, TOTP, mail/payment/IAP credentials and ``ir_config_parameter``
(``database.secret`` signs sessions). Tables created later are readable too
(default privileges); a secret table added by a module installed later stays
readable until ``./odoo db-access`` runs again.

It belongs to ``READ_ONLY_GROUP``, the only group pg_hba.conf lets in from the
networks in ``expose_allow_cidrs``, over SSL. Every session is read-only, with
a statement timeout and a connection limit.

Creating roles needs the bootstrap role, so it uses the same break-glass as
``provision-role`` (a brief restart of the Postgres service).
"""

from __future__ import annotations

import os
import subprocess
import sys
from typing import TYPE_CHECKING

from odoo_cli.core.actions.postgres import (
    _bootstrap_breakglass_enable,
    _bootstrap_needs_breakglass,
    _confirm_or_skip,
    _container_id,
    _pg_exec,
    _ROLE_NAME_RE,
    _sql_ident,
    _sql_literal,
)

if TYPE_CHECKING:
    from odoo_cli.core.runner import Runner


# Tables with credentials, keys or tokens. Missing ones (module not
# installed) are skipped.
SECRET_TABLES = (
    "ir_config_parameter",
    "res_users_apikeys",
    "res_users_settings",
    "res_users_identitycheck",
    "change_password_user",
    "auth_totp_device",
    "res_device",
    "res_device_log",
    "ir_mail_server",
    "fetchmail_server",
    "mail_mail",
    "payment_provider",
    "payment_token",
    "iap_account",
    "account_online_link",
    "account_edi_proxy_client_user",
    "certificate_certificate",
)
# res_users stays readable (who did what) minus these columns.
RES_USERS_SECRET_COLUMNS = ("password", "totp_secret")

# Defaults; per instance: read_only_connection_limit, read_only_statement_timeout.
CONNECTION_LIMIT = 5
STATEMENT_TIMEOUT = "5min"


def database_grant_sql(
    ro_user: str, owners: list[str], extra_tables: list[str] | tuple = ()
) -> str:
    """Grants for one database, run inside it. Idempotent. ``extra_tables``
    (``read_only_exclude_tables``) are closed like the built-in secrets: a
    client's own integration may keep its keys in a custom table."""
    ro = _sql_ident(ro_user)
    tables = ", ".join(_sql_literal(t) for t in (*SECRET_TABLES, *extra_tables))
    columns = ", ".join(_sql_literal(c) for c in RES_USERS_SECRET_COLUMNS)
    statements = [
        # USAGE on every schema, not only public: Odoo's unaccent wrapper
        # calls into unaccent_schema, and the planner inlines it even for a
        # plain count(*). USAGE lets functions resolve, it reads no table.
        f"""DO $$
DECLARE s text;
BEGIN
  FOR s IN SELECT nspname FROM pg_namespace
           WHERE nspname NOT LIKE 'pg\\_%' AND nspname <> 'information_schema' LOOP
    EXECUTE format('GRANT USAGE ON SCHEMA %I TO %I', s, {_sql_literal(ro_user)});
  END LOOP;
END $$;""",
        f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {ro};",
    ]
    statements += [
        f"ALTER DEFAULT PRIVILEGES FOR ROLE {_sql_ident(owner)} IN SCHEMA public "
        f"GRANT SELECT ON TABLES TO {ro};"
        for owner in owners
    ]
    statements.append(f"""DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY[{tables}] LOOP
    IF to_regclass(format('public.%I', t)) IS NOT NULL THEN
      EXECUTE format('REVOKE ALL ON public.%I FROM %I', t, {_sql_literal(ro_user)});
    END IF;
  END LOOP;
  IF to_regclass('public.res_users') IS NOT NULL THEN
    EXECUTE format('REVOKE ALL ON public.res_users FROM %I', {_sql_literal(ro_user)});
    EXECUTE (
      SELECT format('GRANT SELECT (%s) ON public.res_users TO %I',
                    string_agg(quote_ident(column_name), ', '), {_sql_literal(ro_user)})
      FROM information_schema.columns
      WHERE table_schema = 'public' AND table_name = 'res_users'
        AND column_name NOT IN ({columns})
    );
  END IF;
END $$;""")
    return "\n".join(statements)


def role_sql(
    ro_user: str,
    ro_password: str,
    group: str,
    connection_limit: int = CONNECTION_LIMIT,
    statement_timeout: str = STATEMENT_TIMEOUT,
) -> str:
    """Create or refresh the role and its group, in the ``postgres`` db."""
    ro = _sql_ident(ro_user)
    return "\n".join([
        f"""DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = {_sql_literal(group)}) THEN
    CREATE ROLE {_sql_ident(group)} NOLOGIN;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = {_sql_literal(ro_user)}) THEN
    CREATE ROLE {ro} LOGIN;
  END IF;
END $$;""",
        f"ALTER ROLE {ro} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION "
        f"CONNECTION LIMIT {int(connection_limit)} PASSWORD {_sql_literal(ro_password)};",
        f"ALTER ROLE {ro} SET default_transaction_read_only = on;",
        f"ALTER ROLE {ro} SET statement_timeout = {_sql_literal(statement_timeout)};",
        f"ALTER ROLE {ro} SET idle_in_transaction_session_timeout = "
        f"{_sql_literal(statement_timeout)};",
        f"GRANT {_sql_ident(group)} TO {ro};",
    ])


def _query(db_container: str, user: str, password: str, dbname: str, sql: str) -> list[str]:
    result = subprocess.run(
        ["docker", "exec", "-e", f"PGPASSWORD={password}", _container_id(db_container),
         "psql", "-U", user, "-d", dbname, "-tAc", sql],
        capture_output=True, text=True, check=True,
    )
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def _target(runner: "Runner", config: dict, instance: str) -> dict:
    from generators.config_loader import resolve_instance_config

    inst_conf = config["instances"].get(instance)
    if inst_conf is None:
        runner.error(f"Error: instancia '{instance}' no existe o está deshabilitada.")
        sys.exit(1)
    db_name = inst_conf["database"]
    db_conf = config["databases"][db_name]
    if not db_conf.get("create_container", True):
        runner.error(
            f"Error: el Postgres de '{instance}' es externo (create_container: "
            f"false). Los roles se crean en ese servidor, no con docker-odoo."
        )
        sys.exit(1)
    db_filter = resolve_instance_config(inst_conf, config).get("db_filter") or ""
    if not db_filter or db_filter == "*" or "%h" in db_filter or "%d" in db_filter:
        runner.error(
            f"Error: '{instance}' no tiene un db_filter propio y fijo: no se sabe "
            f"qué bases abrir. Definilo en su overwrite_odoo_config."
        )
        sys.exit(1)
    return {
        "instance": instance,
        "inst_conf": inst_conf,
        "db_name": db_name,
        "db_conf": db_conf,
        "db_container": f"db-{db_name}",
        "db_filter": db_filter,
        "bootstrap_user": db_conf.get("bootstrap_user", db_conf["user"]),
        "bootstrap_password": db_conf.get("bootstrap_password", db_conf["password"]),
    }


def _save_credentials(
    runner: "Runner", base_path: str, instance: str, values: dict | None
) -> None:
    """Write (or with ``None`` remove) the read-only credentials."""
    from generators.config_loader import load_full_config
    from odoo_cli.core.actions.instance_state import _write_instances_json

    full_config = load_full_config(base_path)
    inst = full_config["instances"][instance]
    if values is None:
        inst.pop("read_only_user", None)
        inst.pop("read_only_password", None)
    else:
        inst.update(values)
    success, error_message = _write_instances_json(base_path, full_config)
    if not success:
        runner.error(f"\n❌ No se pudo guardar instances.json: {error_message}")
        sys.exit(1)


def _exposure_note(db_conf: dict) -> str | None:
    if not db_conf.get("expose_host_port") or not db_conf.get("expose_allow_cidrs"):
        return (
            "⚠️  El servicio todavía no está publicado a la red: el rol existe "
            "pero nadie de afuera llega. Agregá en databases.<servicio> de "
            "instances.json \"expose_host_port\": true, \"expose_bind_ip\" (la IP "
            "de la red interna del servidor) y \"expose_allow_cidrs\" (las redes "
            "del cliente), y corré './odoo build' + recrear el contenedor de "
            "Postgres."
        )
    return None


def db_access(
    runner: "Runner",
    config: dict,
    instance: str,
    base_path: str = ".",
    revoke: bool = False,
) -> None:
    from generators.config_loader import (
        READ_ONLY_GROUP,
        generate_db_password,
        read_only_role_name,
    )

    t = _target(runner, config, instance)
    inst_conf = t["inst_conf"]
    ro_user = inst_conf.get("read_only_user") or read_only_role_name(instance)
    ro_password = inst_conf.get("read_only_password")
    if not _ROLE_NAME_RE.match(ro_user):
        runner.error(f"Error: 'read_only_user' = '{ro_user}' no es un nombre de rol válido.")
        sys.exit(1)

    action = "QUITAR" if revoke else "DAR"
    runner.info(f"\n=== 🔎 {action} ACCESO DE SOLO LECTURA: {instance} ===\n")
    runner.info(f"  Rol: {ro_user}")
    runner.info(f"  Bases: las que matchean '{t['db_filter']}'")
    if not revoke:
        runner.info(
            "  Sin acceso a: contraseñas, API keys, TOTP, credenciales de "
            "correo/pagos/IAP e ir_config_parameter"
        )
    runner.warn(
        "\n⚠️  Si el rol bootstrap está en NOLOGIN (lo normal), se reinicia el "
        f"contenedor de Postgres '{t['db_container']}': unos segundos sin base "
        "para todas sus instancias.\n"
    )
    if not _confirm_or_skip(runner, "¿Continuar?"):
        runner.info("Cancelado.")
        return

    if not revoke and not ro_password:
        ro_password = generate_db_password()
        _save_credentials(runner, base_path, instance, {
            "read_only_user": ro_user, "read_only_password": ro_password,
        })
        runner.info("✅ Credenciales de solo lectura guardadas en instances.json.")

    container, boot_user, boot_pw = (
        t["db_container"], t["bootstrap_user"], t["bootstrap_password"]
    )
    if _bootstrap_needs_breakglass(container, boot_user, boot_pw):
        _bootstrap_breakglass_enable(runner, container, boot_user, t["db_conf"], t["db_name"])

    try:
        databases = _query(
            container, boot_user, boot_pw, "postgres",
            "SELECT datname || '|' || pg_get_userbyid(datdba) FROM pg_database "
            f"WHERE NOT datistemplate AND datname ~ {_sql_literal(t['db_filter'])} "
            "ORDER BY 1;",
        )
        role_exists = bool(_query(
            container, boot_user, boot_pw, "postgres",
            f"SELECT 1 FROM pg_roles WHERE rolname = {_sql_literal(ro_user)};",
        ))
        if revoke:
            if role_exists:
                for row in databases:
                    db = row.split("|", 1)[0]
                    _pg_exec(runner, container, boot_user, boot_pw, db,
                             f"DROP OWNED BY {_sql_ident(ro_user)};")
                _pg_exec(runner, container, boot_user, boot_pw, "postgres",
                         f"DROP OWNED BY {_sql_ident(ro_user)}; "
                         f"DROP ROLE {_sql_ident(ro_user)};")
        else:
            _pg_exec(runner, container, boot_user, boot_pw, "postgres",
                     role_sql(
                         ro_user, ro_password, READ_ONLY_GROUP,
                         inst_conf.get("read_only_connection_limit", CONNECTION_LIMIT),
                         inst_conf.get("read_only_statement_timeout", STATEMENT_TIMEOUT),
                     ))
            for row in databases:
                db, owner = row.split("|", 1)
                runner.info(f"  - {db}")
                _pg_exec(runner, container, boot_user, boot_pw, "postgres",
                         f"GRANT CONNECT ON DATABASE {_sql_ident(db)} TO {_sql_ident(ro_user)};")
                owners = list(dict.fromkeys([owner, boot_user]))
                _pg_exec(runner, container, boot_user, boot_pw, db,
                         database_grant_sql(
                             ro_user, owners, inst_conf.get("read_only_exclude_tables", ()),
                         ))
    finally:
        _pg_exec(runner, container, boot_user, boot_pw, "postgres",
                 f"ALTER ROLE {_sql_ident(boot_user)} NOLOGIN;", check=False)

    if revoke:
        _save_credentials(runner, base_path, instance, None)
        runner.info(f"\n✅ Acceso de solo lectura quitado: rol '{ro_user}' borrado.\n")
        return

    names = ", ".join(row.split("|", 1)[0] for row in databases) or "(ninguna)"
    db_conf = t["db_conf"]
    host = db_conf.get("expose_bind_ip") or "<IP del servidor>"
    runner.info(
        f"\n✅ Acceso de solo lectura listo.\n"
        f"   Host: {host}   Puerto: {db_conf['port']}   SSL: sslmode=require\n"
        f"   Bases: {names}\n"
        f"   Usuario: {ro_user}   Contraseña: read_only_password de '{instance}' "
        f"en {os.path.join(base_path, 'instances.json')}\n"
    )
    note = _exposure_note(db_conf)
    if note:
        runner.warn(note + "\n")
