"""``./odoo db-access``: Postgres users for the client, declared in instances.json.

Every user lives in the ``db_access`` block of its instance; the command only
makes the database match that declaration (create what is missing, refresh
what exists, drop what is no longer declared -- the last one only after
asking). It can write the declaration itself (interactive menu) or apply a
hand-edited one (``--apply``).

Two kinds of user:

* ``read_only``: for BI tools and reports. SELECT on every table of its
  databases except the ones that hold secrets: password hashes, API keys,
  TOTP, mail/payment/IAP credentials and ``ir_config_parameter``
  (``database.secret`` signs sessions). Tables created later are readable
  too (default privileges); a secret table added by a module installed later
  stays readable until ``./odoo db-access --apply`` runs again. Every session
  is read-only, with a statement timeout and a connection limit.
* ``full``: everything Odoo itself can do on its databases -- it inherits
  the instance's app role (``WITH INHERIT TRUE, SET FALSE``), without being
  able to become it, nor superuser, nor create roles or databases.

Which databases a user reaches is its declared ``databases`` list, enforced
twice: pg_hba.conf lets it in only to those (from its networks, over SSL,
see ``pg_hba_generator``) and it only gets CONNECT on those.

Creating roles needs the bootstrap role, so applying uses the same
break-glass as ``provision-role`` (a brief restart of the Postgres service).
Showing the state does not: any role can read the catalogs.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from typing import TYPE_CHECKING

from odoo_cli.core.actions.postgres import (
    _bootstrap_breakglass_enable,
    _bootstrap_needs_breakglass,
    _confirm_or_skip,
    _container_id,
    _pg_exec,
    _server_version_num,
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

# Defaults; per user in db_access: connection_limit, statement_timeout.
CONNECTION_LIMIT = 5
STATEMENT_TIMEOUT = "5min"


def database_grant_sql(
    ro_user: str, owners: list[str], extra_tables: list[str] | tuple = ()
) -> str:
    """Read-only grants for one database, run inside it. Idempotent.
    ``extra_tables`` (``exclude_tables``) are closed like the built-in secrets: a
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
    """Create or refresh a read-only role and its group, in the ``postgres`` db."""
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


def full_role_sql(
    role: str,
    password: str,
    group: str,
    app_role: str,
    connection_limit: int = CONNECTION_LIMIT,
) -> str:
    """Create or refresh a full-access role, in the ``postgres`` db. It
    inherits the app role (owner of everything Odoo creates) but can't
    ``SET ROLE`` to it, so it never acts as anyone but itself."""
    rw = _sql_ident(role)
    return "\n".join([
        f"""DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = {_sql_literal(group)}) THEN
    CREATE ROLE {_sql_ident(group)} NOLOGIN;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = {_sql_literal(role)}) THEN
    CREATE ROLE {rw} LOGIN;
  END IF;
END $$;""",
        f"ALTER ROLE {rw} LOGIN INHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION "
        f"CONNECTION LIMIT {int(connection_limit)} PASSWORD {_sql_literal(password)};",
        # A role switched from read_only keeps none of its session limits.
        f"ALTER ROLE {rw} RESET default_transaction_read_only;",
        f"ALTER ROLE {rw} RESET statement_timeout;",
        f"ALTER ROLE {rw} RESET idle_in_transaction_session_timeout;",
        f"GRANT {_sql_ident(group)} TO {rw};",
        f"GRANT {_sql_ident(app_role)} TO {rw} WITH INHERIT TRUE, SET FALSE;",
    ])


def _query(db_container: str, user: str, password: str, dbname: str, sql: str) -> list[str]:
    result = subprocess.run(
        ["docker", "exec", "-e", f"PGPASSWORD={password}", _container_id(db_container),
         "psql", "-U", user, "-d", dbname, "-tAc", sql],
        capture_output=True, text=True, check=True,
    )
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


# ------------------------------------------------------------------
# Declared vs. current
# ------------------------------------------------------------------


def declared_users(config: dict, db_name: str) -> dict:
    """Every db-access role declared on service ``db_name``, from all the
    instances that share it (roles belong to the whole cluster):
    ``{role: {**spec, "instance", "app_role", "allow_cidrs"}}``."""
    from generators.config_loader import db_access_users, resolve_instance_db_creds

    db_conf = config["databases"][db_name]
    users = db_access_users(config, db_name)
    for inst_name, inst_conf in config["instances"].items():
        if inst_conf.get("database") != db_name:
            continue
        app_role = resolve_instance_db_creds(inst_conf, db_conf)[0]
        for role in inst_conf.get("db_access") or {}:
            users[role] = {**users[role], "instance": inst_name, "app_role": app_role}
    return users


def current_state_sql(roles: list[str]) -> str:
    """Members of the db-access groups (plus the given roles), with their
    memberships and the databases they have CONNECT on. Any role can read
    this: it needs no break-glass."""
    from generators.config_loader import DB_ACCESS_GROUPS

    groups = ", ".join(_sql_literal(g) for g in sorted(DB_ACCESS_GROUPS.values()))
    named = ", ".join(_sql_literal(r) for r in roles) or "NULL"
    return f"""SELECT r.rolname
  || '|' || coalesce((SELECT string_agg(g.rolname, ',' ORDER BY g.rolname)
                      FROM pg_auth_members m JOIN pg_roles g ON g.oid = m.roleid
                      WHERE m.member = r.oid), '')
  || '|' || coalesce((SELECT string_agg(d.datname, ',' ORDER BY d.datname)
                      FROM pg_database d, aclexplode(d.datacl) a
                      WHERE a.grantee = r.oid AND a.privilege_type = 'CONNECT'), '')
FROM pg_roles r
WHERE r.rolname IN ({named})
   OR r.oid IN (SELECT m.member FROM pg_auth_members m JOIN pg_roles g ON g.oid = m.roleid
                WHERE g.rolname IN ({groups}))
ORDER BY 1;"""


def parse_current_state(rows: list[str]) -> dict:
    state = {}
    for row in rows:
        role, memberships, databases = (row.split("|") + ["", ""])[:3]
        state[role] = {
            "memberships": set(filter(None, memberships.split(","))),
            "databases": set(filter(None, databases.split(","))),
        }
    return state


def wanted_memberships(spec: dict) -> set:
    from generators.config_loader import DB_ACCESS_GROUPS

    wanted = {DB_ACCESS_GROUPS[spec["access"]]}
    if spec["access"] == "full":
        wanted.add(spec["app_role"])
    return wanted


def plan_changes(declared: dict, current: dict) -> dict:
    """What applying would change, role by role.

    ``create``: declared, missing in the database. ``update``: declared and
    present but with other memberships or databases. ``drop``: in a
    db-access group but declared nowhere. ``revoke_databases`` /
    ``revoke_memberships``: what each declared role has and shouldn't.
    """
    changes = {
        "create": [], "update": [], "drop": [],
        "revoke_databases": {}, "revoke_memberships": {},
    }
    for role in sorted(declared):
        spec = declared[role]
        if role not in current:
            changes["create"].append(role)
            continue
        have = current[role]
        extra_dbs = sorted(have["databases"] - set(spec["databases"]))
        extra_roles = sorted(have["memberships"] - wanted_memberships(spec))
        if extra_dbs:
            changes["revoke_databases"][role] = extra_dbs
        if extra_roles:
            changes["revoke_memberships"][role] = extra_roles
        if (
            extra_dbs or extra_roles
            or set(spec["databases"]) - have["databases"]
            or wanted_memberships(spec) - have["memberships"]
        ):
            changes["update"].append(role)
    changes["drop"] = sorted(set(current) - set(declared))
    return changes


# ------------------------------------------------------------------
# Target service
# ------------------------------------------------------------------


def _target(runner: "Runner", config: dict, instance: str) -> dict:
    from generators.config_loader import resolve_db_bootstrap_creds, resolve_instance_db_creds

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
    if not db_conf.get("expose_allow_cidrs"):
        runner.error(
            f"Error: el servicio '{db_name}' no está publicado a ninguna red, así "
            f"que nadie de afuera llegaría a estos usuarios. Agregá en "
            f"databases.{db_name} de instances.json \"expose_host_port\": true, "
            f"\"expose_bind_ip\" (la IP de la red interna del servidor) y "
            f"\"expose_allow_cidrs\" (las redes del cliente), y corré './odoo build'."
        )
        sys.exit(1)
    app_user, app_password = resolve_instance_db_creds(inst_conf, db_conf)
    boot_user, boot_password = resolve_db_bootstrap_creds(db_conf)
    return {
        "instance": instance,
        "inst_conf": inst_conf,
        "db_name": db_name,
        "db_conf": db_conf,
        "db_container": f"db-{db_name}",
        "app_user": app_user,
        "app_password": app_password,
        "bootstrap_user": boot_user,
        "bootstrap_password": boot_password,
    }


def _current_state(t: dict, declared: dict) -> dict:
    rows = _query(
        t["db_container"], t["app_user"], t["app_password"], "postgres",
        current_state_sql(sorted(declared)),
    )
    return parse_current_state(rows)


# ------------------------------------------------------------------
# instances.json
# ------------------------------------------------------------------


def _update_instances_json(runner: "Runner", base_path: str, mutate) -> dict:
    """Apply ``mutate(full_config)`` to instances.json (backup in
    instances.json.bak) and return the reloaded, enabled-only config. An
    edit that doesn't validate is rolled back."""
    from generators.config_loader import load_config, load_full_config
    from odoo_cli.core.actions.instance_state import _write_instances_json

    path = os.path.join(base_path, "instances.json")
    full_config = load_full_config(base_path)
    mutate(full_config)
    shutil.copy2(path, path + ".bak")
    success, error_message = _write_instances_json(base_path, full_config)
    if not success:
        runner.error(f"\n❌ No se pudo guardar instances.json: {error_message}")
        sys.exit(1)
    try:
        return load_config(base_path)
    except ValueError as exc:
        shutil.copy2(path + ".bak", path)
        runner.error(f"\n❌ instances.json quedó inválido, se restauró: {exc}")
        sys.exit(1)


def _fill_missing_passwords(runner: "Runner", base_path: str, config: dict, db_name: str) -> dict:
    """Declared users without ``password`` get one, written to the JSON
    before it reaches the database. Returns the (re)loaded config."""
    from generators.config_loader import generate_db_password

    missing = [
        (inst_name, role)
        for inst_name, inst_conf in config["instances"].items()
        if inst_conf.get("database") == db_name
        for role, spec in (inst_conf.get("db_access") or {}).items()
        if not spec.get("password")
    ]
    if not missing:
        return config

    def mutate(full_config):
        for inst_name, role in missing:
            full_config["instances"][inst_name]["db_access"][role]["password"] = (
                generate_db_password()
            )

    config = _update_instances_json(runner, base_path, mutate)
    runner.info(
        "🔑 Contraseña generada y guardada en instances.json para: "
        + ", ".join(role for _, role in missing)
    )
    return config


# ------------------------------------------------------------------
# Status
# ------------------------------------------------------------------

_ACCESS_LABELS = {"read_only": "solo lectura", "full": "permiso total"}


def _status_rows(declared: dict, current: dict, changes: dict) -> list[tuple]:
    rows = []
    for role in sorted(declared):
        spec = declared[role]
        if role in changes["create"]:
            state = "⏳ falta crear"
        elif role in changes["update"]:
            state = "⏳ difiere del JSON"
        else:
            state = "✅ aplicado"
        rows.append((
            role, _ACCESS_LABELS[spec["access"]], ", ".join(spec["databases"]),
            ", ".join(spec["allow_cidrs"]), state,
        ))
    for role in changes["drop"]:
        rows.append((
            role, "-", ", ".join(sorted(current[role]["databases"])) or "-", "-",
            "⚠️  no declarado (se borra al aplicar)",
        ))
    return rows


def show_status(runner: "Runner", t: dict, declared: dict, current: dict) -> dict:
    changes = plan_changes(declared, current)
    runner.info(f"\n=== 🔎 USUARIOS DE POSTGRES: servicio {t['db_name']} ===\n")
    rows = _status_rows(declared, current, changes)
    if not rows:
        runner.info("  (ninguno declarado en db_access)\n")
        return changes
    header = ("Rol", "Tipo", "Bases", "Redes", "Estado")
    widths = [max(len(str(r[i])) for r in (header, *rows)) for i in range(5)]
    for row in (header, *rows):
        runner.info("  " + "  ".join(str(v).ljust(w) for v, w in zip(row, widths)))
    runner.info("")
    return changes


# ------------------------------------------------------------------
# Apply
# ------------------------------------------------------------------


def _owners_by_database(t: dict) -> dict:
    rows = _query(
        t["db_container"], t["app_user"], t["app_password"], "postgres",
        "SELECT datname || '|' || pg_get_userbyid(datdba) FROM pg_database "
        "WHERE NOT datistemplate AND datallowconn ORDER BY 1;",
    )
    return dict(row.split("|", 1) for row in rows)


def _check_can_apply(runner: "Runner", t: dict, declared: dict, owners: dict) -> None:
    """Problems that would leave a role half-done: stop before touching anything."""
    problems = []
    for role, spec in sorted(declared.items()):
        for db in spec["databases"]:
            if db not in owners:
                problems.append(f"{role}: la base '{db}' no existe en el servicio.")
        if spec["access"] == "full" and spec["app_role"] == t["bootstrap_user"]:
            problems.append(
                f"{role}: '{spec['instance']}' usa el rol bootstrap (superusuario); "
                f"heredarlo daría acceso a todo el servidor. Corré "
                f"'./odoo provision-role {spec['instance']}' primero."
            )
    if any(spec["access"] == "full" for spec in declared.values()):
        version = _server_version_num(t["db_container"], t["app_user"], t["app_password"])
        if version < 160000:
            problems.append(
                "Permiso total necesita Postgres 16 o más nuevo: antes de esa "
                "versión, heredar un rol también permite convertirse en él."
            )
    if problems:
        runner.error("\n❌ No se puede aplicar:\n  - " + "\n  - ".join(problems))
        sys.exit(1)


def _apply_role(
    runner: "Runner", t: dict, role: str, spec: dict, owners: dict, changes: dict
) -> None:
    from generators.config_loader import DB_ACCESS_GROUPS

    container, user, password = (
        t["db_container"], t["bootstrap_user"], t["bootstrap_password"]
    )
    group = DB_ACCESS_GROUPS[spec["access"]]
    limit = spec.get("connection_limit", CONNECTION_LIMIT)
    if spec["access"] == "full":
        sql = full_role_sql(role, spec["password"], group, spec["app_role"], limit)
    else:
        sql = role_sql(
            role, spec["password"], group, limit,
            spec.get("statement_timeout", STATEMENT_TIMEOUT),
        )
    _pg_exec(runner, container, user, password, "postgres", sql)

    for other in changes["revoke_memberships"].get(role, []):
        _pg_exec(runner, container, user, password, "postgres",
                 f"REVOKE {_sql_ident(other)} FROM {_sql_ident(role)};")
    for db in changes["revoke_databases"].get(role, []):
        _drop_in_database(runner, t, role, db, owners.get(db))

    for db in spec["databases"]:
        _pg_exec(runner, container, user, password, "postgres",
                 f"GRANT CONNECT ON DATABASE {_sql_ident(db)} TO {_sql_ident(role)};")
        if spec["access"] == "read_only":
            owners_of_db = list(dict.fromkeys([owners[db], user]))
            _pg_exec(runner, container, user, password, db,
                     database_grant_sql(role, owners_of_db, spec.get("exclude_tables", ())))


def _drop_in_database(runner: "Runner", t: dict, role: str, db: str, owner: str | None) -> None:
    """Take ``role`` out of one database. Whatever it created there goes to
    the database owner instead of being dropped with it."""
    container, user, password = (
        t["db_container"], t["bootstrap_user"], t["bootstrap_password"]
    )
    _pg_exec(runner, container, user, password, "postgres",
             f"REVOKE CONNECT ON DATABASE {_sql_ident(db)} FROM {_sql_ident(role)};")
    statements = []
    if owner:
        statements.append(f"REASSIGN OWNED BY {_sql_ident(role)} TO {_sql_ident(owner)};")
    statements.append(f"DROP OWNED BY {_sql_ident(role)};")
    _pg_exec(runner, container, user, password, db, " ".join(statements))


def _drop_role(runner: "Runner", t: dict, role: str, owners: dict) -> None:
    for db, owner in owners.items():
        if db == "postgres":
            continue
        _drop_in_database(runner, t, role, db, owner)
    _pg_exec(runner, t["db_container"], t["bootstrap_user"], t["bootstrap_password"],
             "postgres",
             f"DROP OWNED BY {_sql_ident(role)}; DROP ROLE {_sql_ident(role)};")


def apply_access(runner: "Runner", config: dict, instance: str, base_path: str = ".") -> None:
    """Make the database match the ``db_access`` declarations of every
    instance on the service of ``instance``."""
    from generators.config_loader import load_config
    from generators.pg_hba_generator import write_hba_files

    t = _target(runner, config, instance)
    config = _fill_missing_passwords(runner, base_path, config, t["db_name"])
    t = _target(runner, config, instance)
    declared = declared_users(config, t["db_name"])
    current = _current_state(t, declared)
    changes = show_status(runner, t, declared, current)
    owners = _owners_by_database(t)
    _check_can_apply(runner, t, declared, owners)

    drop = changes["drop"]
    if drop:
        runner.warn(
            "⚠️  Estos roles ya no están en instances.json y se van a BORRAR "
            "(lo que hayan creado pasa al dueño de cada base): " + ", ".join(drop)
        )
        if not _confirm_or_skip(runner, "¿Borrarlos?"):
            drop = []
            runner.info("Se dejan como están.")
    if not declared and not drop:
        runner.info("Nada que aplicar.")
        return

    runner.warn(
        "\n⚠️  Si el rol bootstrap está en NOLOGIN (lo normal), se reinicia el "
        f"contenedor de Postgres '{t['db_container']}': unos segundos sin base "
        "para todas sus instancias.\n"
    )
    if not _confirm_or_skip(runner, "¿Aplicar?"):
        runner.info("Cancelado.")
        return

    container, boot_user, boot_pw = (
        t["db_container"], t["bootstrap_user"], t["bootstrap_password"]
    )
    if _bootstrap_needs_breakglass(container, boot_user, boot_pw):
        _bootstrap_breakglass_enable(runner, container, boot_user, t["db_conf"], t["db_name"])
    try:
        for role in drop:
            runner.info(f"  - borrando {role}")
            _drop_role(runner, t, role, owners)
        for role in sorted(declared):
            runner.info(f"  - {role}: {', '.join(declared[role]['databases'])}")
            _apply_role(runner, t, role, declared[role], owners, changes)
        # pg_hba.conf names each role and its databases: rewrite and reload.
        write_hba_files(base_path, load_config(base_path))
        _pg_exec(runner, container, boot_user, boot_pw, "postgres", "SELECT pg_reload_conf();")
    finally:
        _pg_exec(runner, container, boot_user, boot_pw, "postgres",
                 f"ALTER ROLE {_sql_ident(boot_user)} NOLOGIN;", check=False)

    host = t["db_conf"].get("expose_bind_ip") or "<IP del servidor>"
    runner.info(
        f"\n✅ Usuarios aplicados.\n"
        f"   Host: {host}   Puerto: {t['db_conf']['port']}   SSL: sslmode=require\n"
        f"   Contraseñas: db_access.<rol>.password en "
        f"{os.path.join(base_path, 'instances.json')}\n"
    )
    if not t["db_conf"].get("expose_host_port"):
        runner.warn(
            "⚠️  El servicio no tiene expose_host_port: los roles existen pero "
            "nadie de afuera llega hasta que lo publiques y recrees el contenedor.\n"
        )


# ------------------------------------------------------------------
# Interactive
# ------------------------------------------------------------------


def _prompt_new_user(runner: "Runner", config: dict, instance: str, declared: dict) -> tuple:
    from generators.config_loader import full_access_role_name, read_only_role_name
    from odoo_cli.core.instance import list_instance_databases
    from odoo_cli.core.prompts import prompt_selection

    access = prompt_selection(
        runner, [("Solo lectura", "read_only"), ("Permiso total", "full")], "Tipo de usuario",
    )
    if access is None:
        return None, None
    name_for = read_only_role_name if access == "read_only" else full_access_role_name
    role = name_for(instance)
    if role in declared:
        role = runner.prompt_text(
            f"'{role}' ya existe. Nombre del rol nuevo", default=f"{role}_2"
        ).strip()

    databases = list_instance_databases(config, instance)
    if databases is None:
        runner.error(f"Error: no se pudieron listar las bases de '{instance}'. ¿Está levantado su Postgres?")
        sys.exit(1)
    if not databases:
        runner.error(f"Error: '{instance}' no tiene bases todavía.")
        sys.exit(1)
    if len(databases) == 1:
        runner.info(f"Base: {databases[0]} (la única de '{instance}')")
    else:
        databases = prompt_selection(
            runner, [(db, db) for db in databases], "Bases a las que entra", multi=True,
        )
        if not databases:
            runner.info("Sin bases elegidas: cancelado.")
            return None, None
    return role, {"access": access, "databases": databases}


def db_access(
    runner: "Runner",
    config: dict,
    instance: str,
    base_path: str = ".",
    apply: bool = False,
) -> None:
    """Show the instance's service users and offer to add, remove or apply.
    ``apply=True`` skips the menu and applies instances.json as it is."""
    from generators.config_loader import generate_db_password
    from odoo_cli.core.prompts import prompt_selection

    if apply:
        apply_access(runner, config, instance, base_path)
        return

    t = _target(runner, config, instance)
    declared = declared_users(config, t["db_name"])
    show_status(runner, t, declared, _current_state(t, declared))

    own = sorted(config["instances"][instance].get("db_access") or {})
    options = [("Agregar usuario", "add")]
    if own:
        options.append(("Quitar usuario", "remove"))
    options += [("Aplicar instances.json", "apply"), ("Salir", None)]
    choice = prompt_selection(runner, options, f"db-access: {instance}")

    if choice == "add":
        role, spec = _prompt_new_user(runner, config, instance, declared)
        if role is None:
            return
        spec["password"] = generate_db_password()

        def mutate(full_config):
            full_config["instances"][instance].setdefault("db_access", {})[role] = spec

        config = _update_instances_json(runner, base_path, mutate)
        runner.info(f"✅ '{role}' declarado en instances.json.")
    elif choice == "remove":
        role = prompt_selection(runner, [(r, r) for r in own], "Usuario a quitar")
        if role is None:
            return

        def mutate(full_config):
            block = full_config["instances"][instance]["db_access"]
            block.pop(role, None)
            if not block:
                full_config["instances"][instance].pop("db_access")

        config = _update_instances_json(runner, base_path, mutate)
        runner.info(f"✅ '{role}' quitado de instances.json.")
    elif choice != "apply":
        return

    apply_access(runner, config, instance, base_path)
