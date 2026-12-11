"""
Loads and validates instances.json configuration.
Resolves odoo_config references and applies overwrite_odoo_config merges.
"""

import ipaddress
import json
import os
import sys
import re
import secrets
import string


def _strip_json_comments(text: str) -> str:
    """Remove ``//`` comments from JSON-like text, preserving them inside strings.

    The team's ``instances.json`` is documented inline with ``//`` comments
    (like JSON5/JSONC). Python's :func:`json.load` does NOT understand those,
    so we strip them here before parsing.

    The parser walks the text char-by-char and is aware of:

    * single- and double-quoted strings (``"..."`` and ``'...'``)
    * escaped quotes inside strings (``\\"``)
    * line comments starting with ``//`` outside of strings

    Anything between an opening quote and its matching closing quote is kept
    verbatim, even if it contains ``//`` (e.g. ``"https://example.com"``).
    """
    out = []
    i = 0
    n = len(text)
    in_string = False
    string_char = None

    while i < n:
        ch = text[i]

        # Start of a string literal.
        if not in_string and ch in ('"', "'"):
            in_string = True
            string_char = ch
            out.append(ch)
            i += 1
            continue

        # Inside a string: handle escapes and end of string.
        if in_string:
            if ch == '\\' and i + 1 < n:
                # Preserve escape sequence (e.g. \" or \\).
                out.append(ch)
                out.append(text[i + 1])
                i += 2
                continue
            if ch == string_char:
                in_string = False
                string_char = None
            out.append(ch)
            i += 1
            continue

        # Outside a string: detect // line comment.
        if ch == '/' and i + 1 < n and text[i + 1] == '/':
            # Skip until end of line (but keep the newline).
            while i < n and text[i] != '\n':
                i += 1
            continue

        out.append(ch)
        i += 1

    return ''.join(out)


def load_config(base_path):
    """Load instances.json from the project root and filter enabled ones."""
    config_path = os.path.join(base_path, "instances.json")
    if not os.path.exists(config_path):
        print(f"Error: instances.json no encontrado en {base_path}")
        print("Copia instances.example.json a instances.json y configúralo.")
        sys.exit(1)

    with open(config_path, "r") as f:
        raw = f.read()
    config = json.loads(_strip_json_comments(raw))

    # "At least one instance" applies to the file, not to the enabled
    # subset: with every instance disabled the CLI must still load, or
    # './odoo enable' could never undo it.
    if "instances" in config and not config["instances"]:
        raise ValueError("Debe haber al menos una instancia definida")

    # Filter instances: keep only those with "enabled": true (or without the flag)
    if "instances" in config:
        config["instances"] = {
            name: inst
            for name, inst in config["instances"].items()
            if inst.get("enabled", True)
        }

    _validate_config(config, require_instances=False)
    return config


def load_full_config(base_path):
    """Load instances.json from the project root WITHOUT filtering.

    Use this when the caller needs to see / toggle the ``enabled`` flag
    (e.g. the interactive TUI). For dispatch paths (./odoo CLI, generators)
    prefer :func:`load_config`, which enforces the enabled filter.

    The same validation as ``load_config`` is applied to the unfiltered
    structure so that downstream resolvers don't see inconsistent data.
    """
    config_path = os.path.join(base_path, "instances.json")
    if not os.path.exists(config_path):
        print(f"Error: instances.json no encontrado en {base_path}")
        print("Copia instances.example.json a instances.json y configúralo.")
        sys.exit(1)

    with open(config_path, "r") as f:
        raw = f.read()
    config = json.loads(_strip_json_comments(raw))

    _validate_config(config)
    return config


def is_instance_enabled(inst_conf) -> bool:
    """Return whether an instance config block is enabled.

    Defaults to ``True`` when the flag is missing, matching the behaviour
    of :func:`load_config`.
    """
    return inst_conf.get("enabled", True)


def is_production_instance(inst_conf) -> bool:
    """Return whether an instance is flagged as production.

    Defaults to ``False`` (non-production) when the flag is missing.
    Used to gate destructive CLI actions (see ``remove_odoo``) and to
    forbid ``dev_mode`` from ever reaching a production container.
    """
    return bool(inst_conf.get("production", False))


def _validate_config(config, require_instances=True):
    """Validate the configuration structure.

    ``require_instances=False`` is for an already ``enabled``-filtered
    config, where an empty set just means every instance is disabled.
    """
    required_sections = ["odoo_configs", "databases", "instances"]
    for section in required_sections:
        if section not in config:
            raise ValueError(f"Sección '{section}' requerida en instances.json")

    if require_instances and not config["instances"]:
        raise ValueError("Debe haber al menos una instancia definida")

    # Validate each database
    for db_name, db_conf in config["databases"].items():
        _validate_database(db_name, db_conf)

    # Validate each instance
    for inst_name, inst_conf in config["instances"].items():
        _validate_instance(inst_name, inst_conf, config)

    # A managed database and an instance with the same name both get a
    # "<name>-data" volume in the generated compose file.
    for name in config["instances"]:
        db_conf = config["databases"].get(name)
        if db_conf is not None and db_conf.get("create_container", True):
            raise ValueError(
                f"La base de datos y la instancia se llaman igual ('{name}'): "
                f"ambas generan el volumen '{name}-data'. Renombrá la base "
                f"(ej. '{name}-pg') y su referencia en 'database' de la instancia."
            )

    _validate_db_access_roles(config)
    _validate_cron_dbfilter_isolation(config)


def _validate_database(db_name, db_conf):
    """Validate a database configuration."""
    required = ["postgres_version", "port", "user", "password"]
    for field in required:
        if field not in db_conf:
            raise ValueError(
                f"Database '{db_name}': campo '{field}' requerido"
            )

    create_container = db_conf.get("create_container", True)
    if not create_container and "host" not in db_conf:
        raise ValueError(
            f"Database '{db_name}': 'host' requerido cuando create_container=false"
        )

    _validate_exposure(db_name, db_conf)


def _validate_exposure(db_name, db_conf):
    """``expose_bind_ip`` / ``expose_allow_cidrs`` only make sense on a
    published port, and a typo'd network must fail here, not in pg_hba.conf
    where Postgres refuses to start."""
    bind_ip = db_conf.get("expose_bind_ip")
    cidrs = db_conf.get("expose_allow_cidrs")
    if (bind_ip or cidrs) and not db_conf.get("expose_host_port", False):
        raise ValueError(
            f"Database '{db_name}': 'expose_bind_ip'/'expose_allow_cidrs' "
            f"requieren 'expose_host_port': true"
        )
    if bind_ip:
        try:
            ipaddress.ip_address(bind_ip)
        except ValueError:
            raise ValueError(
                f"Database '{db_name}': 'expose_bind_ip' = '{bind_ip}' no es una IP"
            ) from None
    if cidrs is None:
        return
    if not isinstance(cidrs, list) or not cidrs:
        raise ValueError(
            f"Database '{db_name}': 'expose_allow_cidrs' debe ser una lista de "
            f"redes, por ejemplo [\"192.168.1.0/24\"]"
        )
    for cidr in cidrs:
        try:
            ipaddress.ip_network(cidr, strict=False)
        except (TypeError, ValueError):
            raise ValueError(
                f"Database '{db_name}': '{cidr}' en 'expose_allow_cidrs' no es "
                f"una red válida (ejemplo: 192.168.1.0/24)"
            ) from None


def _validate_instance(inst_name, inst_conf, config):
    """Validate an instance configuration."""
    required = ["odoo_version", "external_port", "database", "odoo_config"]
    for field in required:
        if field not in inst_conf:
            raise ValueError(
                f"Instancia '{inst_name}': campo '{field}' requerido"
            )

    # Validate references
    if inst_conf["database"] not in config["databases"]:
        raise ValueError(
            f"Instancia '{inst_name}': database '{inst_conf['database']}' "
            f"no existe en la sección databases"
        )

    if inst_conf["odoo_config"] not in config["odoo_configs"]:
        raise ValueError(
            f"Instancia '{inst_name}': odoo_config '{inst_conf['odoo_config']}' "
            f"no existe en la sección odoo_configs"
        )

    # Validate 'production' flag type and its interaction with 'dev_mode'.
    # A typo'd non-bool value here would silently defeat the remove_odoo
    # safety gate (is_production_instance), so reject it outright rather
    # than coercing it.
    if "production" in inst_conf and not isinstance(inst_conf["production"], bool):
        raise ValueError(
            f"Instancia '{inst_name}': 'production' debe ser true/false, "
            f"no {inst_conf['production']!r}"
        )

    _validate_db_access(inst_name, inst_conf, config)

    odoo_conf = resolve_instance_config(inst_conf, config)
    if odoo_conf.get("dev_mode", False) and is_production_instance(inst_conf):
        raise ValueError(
            f"Instancia '{inst_name}': 'dev_mode' no puede estar activo junto a "
            f"'production': true (usá './odoo update' en su lugar)."
        )

    # Validate unique external_port
    ports = [
        v["external_port"]
        for k, v in config["instances"].items()
    ]
    if len(ports) != len(set(ports)):
        raise ValueError("Los external_port de las instancias deben ser únicos")


# Keys of the first './odoo db-access' (one read-only role per instance),
# replaced by the "db_access" block.
_LEGACY_DB_ACCESS_KEYS = (
    "read_only_user", "read_only_password", "read_only_connection_limit",
    "read_only_statement_timeout", "read_only_exclude_tables",
)
_DB_ACCESS_KEYS = {
    "access", "databases", "allow_cidrs", "password",
    "connection_limit", "statement_timeout", "exclude_tables",
}
_READ_ONLY_ONLY_KEYS = ("statement_timeout", "exclude_tables")
# Odoo accepts these characters in a database name; anything else would
# also need quoting in pg_hba.conf.
_DB_NAME_RE = re.compile(r"[A-Za-z0-9_.-]+")
_ROLE_RE = re.compile(r"[a-z_][a-z0-9_]{0,62}")


def _validate_db_access(inst_name, inst_conf, config):
    """The "db_access" block: the Postgres users './odoo db-access' keeps in
    the database. Everything here ends up in SQL or in pg_hba.conf, so
    anything but the expected shape is rejected."""
    legacy = [k for k in _LEGACY_DB_ACCESS_KEYS if k in inst_conf]
    if legacy:
        role = inst_conf.get("read_only_user") or read_only_role_name(inst_name)
        raise ValueError(
            f"Instancia '{inst_name}': {', '.join(legacy)} ya no se usan. Los "
            f"usuarios se declaran en \"db_access\", por ejemplo:\n"
            f"  \"db_access\": {{\"{role}\": {{\"access\": \"read_only\", "
            f"\"databases\": [\"<base>\"], \"password\": \"<la actual>\"}}}}"
        )
    users = inst_conf.get("db_access")
    if users is None:
        return
    where = f"Instancia '{inst_name}', db_access"
    if not isinstance(users, dict):
        raise ValueError(f"{where}: debe ser un objeto {{\"<rol>\": {{...}}}}")

    db_conf = config["databases"][inst_conf["database"]]
    service_cidrs = db_conf.get("expose_allow_cidrs")
    if users and not service_cidrs:
        raise ValueError(
            f"{where}: el servicio '{inst_conf['database']}' no tiene "
            f"'expose_allow_cidrs', así que no hay pg_hba que filtre quién entra. "
            f"Agregá en databases.{inst_conf['database']} \"expose_host_port\": "
            f"true, \"expose_bind_ip\" y \"expose_allow_cidrs\"."
        )
    db_filter = resolve_instance_config(inst_conf, config).get("db_filter") or ""
    if users and not has_fixed_db_filter(db_filter):
        raise ValueError(
            f"{where}: la instancia necesita un db_filter propio y fijo para "
            f"saber qué bases son suyas. Definilo en su overwrite_odoo_config."
        )
    service_networks = [ipaddress.ip_network(c, strict=False) for c in service_cidrs or ()]

    for role, spec in users.items():
        at = f"{where}.{role}"
        if not isinstance(role, str) or not _ROLE_RE.fullmatch(role):
            raise ValueError(
                f"{where}: '{role}' no es un nombre de rol válido (minúsculas, "
                f"números y '_', hasta 63)"
            )
        if not isinstance(spec, dict):
            raise ValueError(f"{at}: debe ser un objeto con \"access\" y \"databases\"")
        unknown = set(spec) - _DB_ACCESS_KEYS
        if unknown:
            raise ValueError(f"{at}: claves desconocidas: {', '.join(sorted(unknown))}")
        access = spec.get("access")
        if access not in DB_ACCESS_GROUPS:
            raise ValueError(f"{at}: \"access\" debe ser \"read_only\" o \"full\"")
        if access != "read_only":
            for key in _READ_ONLY_ONLY_KEYS:
                if key in spec:
                    raise ValueError(f"{at}: '{key}' solo aplica a \"read_only\"")

        databases = spec.get("databases")
        if not isinstance(databases, list) or not databases:
            raise ValueError(f"{at}: \"databases\" debe ser una lista con al menos una base")
        for db in databases:
            if not isinstance(db, str) or not _DB_NAME_RE.fullmatch(db):
                raise ValueError(f"{at}: '{db}' no es un nombre de base válido")
            # Same match as the database listing (Postgres '~', unanchored).
            if not re.search(db_filter, db):
                raise ValueError(
                    f"{at}: la base '{db}' no es de esta instancia (no matchea su "
                    f"db_filter '{db_filter}')"
                )

        cidrs = spec.get("allow_cidrs")
        if cidrs is not None:
            if not isinstance(cidrs, list) or not cidrs:
                raise ValueError(f"{at}: \"allow_cidrs\" debe ser una lista de redes")
            for cidr in cidrs:
                try:
                    network = ipaddress.ip_network(cidr, strict=False)
                except (TypeError, ValueError):
                    raise ValueError(f"{at}: '{cidr}' no es una red válida") from None
                if not any(
                    network.version == allowed.version and network.subnet_of(allowed)
                    for allowed in service_networks
                ):
                    raise ValueError(
                        f"{at}: '{cidr}' no está dentro de expose_allow_cidrs del "
                        f"servicio ({', '.join(service_cidrs)})"
                    )

        password = spec.get("password")
        if password is not None and (not isinstance(password, str) or not password):
            raise ValueError(f"{at}: \"password\" debe ser un texto no vacío")
        limit = spec.get("connection_limit")
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1):
            raise ValueError(f"{at}: \"connection_limit\" debe ser un entero >= 1")
        timeout = spec.get("statement_timeout")
        if timeout is not None and not (
            isinstance(timeout, str) and re.fullmatch(r"\d+\s*(ms|s|min|h)", timeout)
        ):
            raise ValueError(
                f"{at}: \"statement_timeout\" debe ser como \"5min\", \"30s\" o \"1h\""
            )
        tables = spec.get("exclude_tables")
        if tables is not None and not (
            isinstance(tables, list)
            and all(isinstance(t, str) and re.fullmatch(r"[a-z_][a-z0-9_]*", t) for t in tables)
        ):
            raise ValueError(
                f"{at}: \"exclude_tables\" debe ser una lista de nombres de tabla "
                f"(minúsculas, números y '_')"
            )


def _validate_db_access_roles(config):
    """Roles belong to the whole Postgres cluster: two instances sharing a
    service can't declare the same one, nor take a role Odoo already uses."""
    for db_name, db_conf in config["databases"].items():
        reserved = {
            "postgres", READ_ONLY_GROUP, READ_WRITE_GROUP,
            db_conf.get("user"), resolve_db_bootstrap_creds(db_conf)[0],
        }
        seen = {}
        for inst_name, inst_conf in config["instances"].items():
            if inst_conf.get("database") != db_name:
                continue
            reserved.add(resolve_instance_db_creds(inst_conf, db_conf)[0])
            for role in inst_conf.get("db_access") or {}:
                if role in seen:
                    raise ValueError(
                        f"El rol '{role}' está declarado en db_access de "
                        f"'{seen[role]}' y de '{inst_name}', que comparten el "
                        f"servicio '{db_name}'. Cada rol va en una sola instancia."
                    )
                seen[role] = inst_name
        for role, inst_name in seen.items():
            if role in reserved:
                raise ValueError(
                    f"Instancia '{inst_name}', db_access: '{role}' ya lo usa Odoo "
                    f"o Postgres en el servicio '{db_name}'. Elegí otro nombre."
                )


def _validate_cron_dbfilter_isolation(config):
    """Odoo NO aplica 'dbfilter' al ejecutar cron (ir.cron) -- confirmado
    leyendo el codigo fuente real de Odoo 14.0/16.0/17.0/19.0. 'dbfilter'
    solo rige el ruteo HTTP (selector de bases, sesion). Cuando varias
    instancias comparten un mismo servicio de Postgres, el cron de una
    puede terminar procesando (y modificando) datos de las bases de las
    OTRAS instancias -- esto ya paso en produccion
    (integra-maintenance-comercial-19.0.1 -> integra-maintenance-19.0.1,
    ambas sobre 'pg16').

    La proteccion real es a nivel de Postgres, no de Odoo: cada instancia
    necesita su PROPIO rol (dueno solo de sus propias bases), asi el filtro
    nativo de list_dbs() (datdba=current_user) ya alcanza sin tocar cron.
    Por eso, cuando >1 instancia comparte 'database' y el cron esta activo
    (max_cron_threads != 0), cada instancia del grupo DEBE tener:
      - un 'db_filter' especifico (no vacio, no '*', sin placeholders
        %h/%d -- el cron no tiene un host de request que resolver), Y
      - credenciales propias ('db_user'/'db_password' a nivel de instancia,
        no heredadas del servicio de base de datos compartido) -- sin esto,
        el db_filter por si solo no aisla nada a nivel de Postgres.

    Escape hatch legitimo: 'max_cron_threads': 0 (instancia sin cron, sin
    este riesgo, no exige nada de lo anterior)."""
    from collections import defaultdict

    groups = defaultdict(list)
    for inst_name, inst_conf in config["instances"].items():
        groups[inst_conf["database"]].append(inst_name)

    for db_name, inst_names in groups.items():
        if len(inst_names) <= 1:
            continue

        filter_violations = []
        placeholder_violations = []
        credential_violations = []
        for inst_name in inst_names:
            inst_conf = config["instances"][inst_name]
            odoo_conf = resolve_instance_config(inst_conf, config)
            db_filter = odoo_conf.get("db_filter") or ""
            max_cron_threads = odoo_conf.get("max_cron_threads", 1)

            if max_cron_threads == 0:
                continue  # escape hatch legitimo: sin cron, sin riesgo

            if not db_filter or db_filter == "*":
                filter_violations.append(inst_name)
            elif "%h" in db_filter or "%d" in db_filter:
                placeholder_violations.append(inst_name)

            if not inst_conf.get("db_user") or not inst_conf.get("db_password"):
                credential_violations.append(inst_name)

        # 'db_user' debe identificar un rol REALMENTE distinto por instancia
        # -- esto se chequea para todo el grupo, sin el escape hatch de
        # max_cron_threades: 0, porque un rol compartido por error rompe el
        # aislamiento de Postgres (ambas instancias terminan viendo/pudiendo
        # tocar la union de las bases de las dos) independientemente de si
        # alguna corre cron o no.
        db_users_seen = defaultdict(list)
        for inst_name in inst_names:
            db_user = config["instances"][inst_name].get("db_user")
            if db_user:
                db_users_seen[db_user].append(inst_name)

        duplicate_role_violations = {
            db_user: insts for db_user, insts in db_users_seen.items() if len(insts) > 1
        }

        shared_service_user = config["databases"][db_name].get("user")
        reused_shared_role_violations = [
            inst_name for inst_name in inst_names
            if config["instances"][inst_name].get("db_user") == shared_service_user
            and shared_service_user
        ]

        if not (filter_violations or placeholder_violations or credential_violations
                or duplicate_role_violations or reused_shared_role_violations):
            continue

        lines = [
            f"Instancia(s) inseguras compartiendo el servicio de base de "
            f"datos '{db_name}' (grupo: {', '.join(inst_names)}):",
            "",
        ]

        if filter_violations:
            lines += [
                "Sin 'db_filter' especifico:",
                *(f"  - {n}" for n in filter_violations),
                "",
            ]

        if placeholder_violations:
            lines += [
                "'db_filter' usa %h/%d (placeholders de host, no resolubles "
                "desde cron -- no hay una peticion HTTP detras):",
                *(f"  - {n}" for n in placeholder_violations),
                "",
            ]

        if credential_violations:
            lines += [
                "Sin 'db_user'/'db_password' propios (dependen del rol "
                "compartido del servicio, sin aislamiento real de Postgres):",
                *(f"  - {n}" for n in credential_violations),
                "",
            ]

        if duplicate_role_violations:
            lines += ["'db_user' repetido entre instancias del mismo grupo (no son roles realmente distintos -- Postgres ve un solo rol, dueno de la union de bases de ambas):"]
            for db_user, insts in duplicate_role_violations.items():
                lines.append(f"  - '{db_user}' usado por: {', '.join(insts)}")
            lines.append("")

        if reused_shared_role_violations:
            lines += [
                f"'db_user' igual al rol compartido del servicio ('{shared_service_user}') -- no es un rol dedicado, es el mismo que ya usan las demas instancias sin credenciales propias:",
                *(f"  - {n}" for n in reused_shared_role_violations),
                "",
            ]

        lines += [
            "Por que las dos cosas son obligatorias juntas: Odoo NO aplica "
            "'dbfilter' al ejecutar cron (ir.cron), solo al ruteo HTTP -- ya "
            "paso en produccion que el cron de una instancia proceso datos "
            "de la base de OTRA instancia del mismo servicio "
            "(integra-maintenance-comercial-19.0.1 -> "
            "integra-maintenance-19.0.1). La proteccion real es que cada "
            "instancia tenga su PROPIO rol de Postgres, dueno solo de sus "
            "propias bases -- eso tambien evita que una base de una version "
            "de Odoo (ej. 17.0) termine usandose desde una instancia de otra "
            "version (ej. 19.0).",
            "",
            "Para arreglar cada instancia listada arriba, en su nivel raiz "
            "(no dentro de overwrite_odoo_config):",
            "  - Agregar 'db_user'/'db_password' con un rol dedicado (distinto "
            "al de cualquier otra instancia del grupo y al rol compartido del "
            "servicio), y un 'db_filter' especifico en overwrite_odoo_config "
            "(ej. '^integra\\-17\\.0'). Correr el aprovisionamiento del rol "
            "antes de levantar la instancia con esas credenciales.",
            "  - O, si esta instancia NO debe correr cron (solo se usa para "
            "explorar otra base), poner 'max_cron_threads': 0 explicitamente "
            "en overwrite_odoo_config -- deja constancia de que es "
            "intencional, no un olvido.",
        ]

        raise ValueError("\n".join(lines))


def resolve_instance_config(inst_conf, config):
    """
    Resolve the effective odoo config for an instance.
    Takes the base odoo_config and applies overwrite_odoo_config on top.
    """
    base_config_name = inst_conf["odoo_config"]
    base_config = dict(config["odoo_configs"][base_config_name])

    overwrite = inst_conf.get("overwrite_odoo_config", {})
    base_config.update(overwrite)

    return base_config


def resolve_db_config(inst_conf, config):
    """Resolve the database configuration for an instance.

    An instance can optionally connect with its own dedicated Postgres role
    (see 'provision-role') instead of the role shared by every instance on
    this database service. When 'db_user'/'db_password' are set at the
    instance's root level, they override the service-level 'user'/'password'
    here so every consumer (compose generation, 'pw', 'psql', ...) resolves
    to the same credentials without duplicating this fallback logic. Falls
    back to the service-level role when not set, so existing instances are
    unaffected.
    """
    db_name = inst_conf["database"]
    db_conf = config["databases"][db_name]
    if "db_user" in inst_conf or "db_password" in inst_conf:
        db_conf = {
            **db_conf,
            "user": inst_conf.get("db_user", db_conf["user"]),
            "password": inst_conf.get("db_password", db_conf["password"]),
        }
    return db_conf


def dedicated_role_name(name):
    """Postgres role for the instance. provision-role interpolates it into SQL
    unquoted, so it must be a plain identifier: lowercase alnum + underscores."""
    return "app_" + re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def read_only_role_name(name):
    """Read-only Postgres role for the instance (``./odoo db-access``)."""
    return "ro_" + re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def full_access_role_name(name):
    """Full-access Postgres role for the instance (``./odoo db-access``)."""
    return "rw_" + re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


# NOLOGIN groups the db-access roles belong to. pg_hba.conf lets each role in
# only to its declared databases, then rejects both groups everywhere else.
READ_ONLY_GROUP = "readonly_access"
READ_WRITE_GROUP = "readwrite_access"
DB_ACCESS_GROUPS = {"read_only": READ_ONLY_GROUP, "full": READ_WRITE_GROUP}


def has_fixed_db_filter(db_filter):
    """A db_filter that names the instance's own databases: not missing,
    not '*', and without the per-request %h/%d placeholders."""
    return bool(db_filter) and db_filter != "*" and "%h" not in db_filter and "%d" not in db_filter


def db_access_users(config, db_name):
    """Declared db-access roles of every instance on service ``db_name``:
    ``{role: spec}`` with ``allow_cidrs`` resolved to the service's."""
    cidrs = config["databases"][db_name].get("expose_allow_cidrs") or []
    users = {}
    for inst_conf in config["instances"].values():
        if inst_conf.get("database") != db_name:
            continue
        for role, spec in (inst_conf.get("db_access") or {}).items():
            users[role] = {**spec, "allow_cidrs": spec.get("allow_cidrs") or list(cidrs)}
    return users


def dedicated_db_filter(name):
    """Default db_filter for an instance with its own role: its name as prefix."""
    return f"^{re.escape(name)}"


def generate_db_password(length=24):
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def resolve_instance_db_creds(inst_conf, db_conf):
    """Resolve the Postgres credentials an instance must connect with: its
    own dedicated role (``db_user``/``db_password``, instance root level)
    if it has one, falling back to the shared service role otherwise.

    Matters beyond just "which user": an instance migrated to a dedicated
    role (via ``./odoo provision-role``) has ``REVOKE CONNECT ... FROM
    PUBLIC`` applied to its databases, so the shared service role can no
    longer connect to them at all -- using the wrong credentials here
    doesn't just pick a less-specific role, it fails outright with
    "permission denied for database ... User does not have CONNECT
    privilege." Any code that opens its own connection to an instance's
    database (rather than going through the Odoo process, which already
    gets the right ones from compose) must resolve creds through this
    function, not read ``db_conf['user']``/``['password']`` directly.
    """
    db_user = inst_conf.get("db_user", db_conf["user"])
    db_password = inst_conf.get("db_password", db_conf["password"])
    return db_user, db_password


def resolve_db_bootstrap_creds(db_conf):
    """Resolve the cluster's bootstrap role for a database service: the
    initdb superuser Postgres creates on the volume and never lets lose
    that attribute (``bootstrap_user``/``bootstrap_password``, falling back
    to the shared service role when unset).

    Per-instance roles and the shared service role are deliberately
    non-superuser (see [[resolve_instance_db_creds]]), so operations that
    require superuser -- e.g. ``CREATE EXTENSION`` for a non-trusted
    extension on a freshly created database -- must authenticate as this
    role instead. Only use it for that kind of one-off privileged
    bootstrap step, never as the role an instance or script connects with
    day to day.
    """
    bootstrap_user = db_conf.get("bootstrap_user", db_conf["user"])
    bootstrap_password = db_conf.get("bootstrap_password", db_conf["password"])
    return bootstrap_user, bootstrap_password


def get_db_host(db_name, db_conf):
    """
    Get the DB host for a given database config.
    For managed DBs, returns the container name (reachable via Docker's
    internal DNS on the shared network — no host port forwarding involved).
    For external DBs, returns the host.
    """
    create_container = db_conf.get("create_container", True)
    if create_container:
        return f"db-{db_name}"
    return db_conf["host"]


def get_db_internal_port(db_conf):
    """Return the port Postgres listens on *inside* its container.

    ``db_conf['port']`` is the **host-side** port used only when
    ``expose_host_port`` is enabled (``ports: "<port>:5432"`` in compose).
    Containers always talk to Postgres over the internal Docker network,
    where the postgres image listens on 5432 regardless of the host
    mapping. Use this from CLI helpers (``odoo pw``, ``odoo_restore``,
    ``psql_connect``) that run ``docker exec`` inside the Odoo container,
    and anything else that connects to Postgres from another container.
    External databases may override via ``db_conf['internal_port']``.
    """
    return int(db_conf.get("internal_port", 5432))


def get_unique_odoo_versions(config):
    """Get the set of unique Odoo versions across all instances."""
    return set(
        inst["odoo_version"]
        for inst in config["instances"].values()
    )


def get_managed_databases(config):
    """Get databases that need a container (create_container=true or default),
    restricted to those actually referenced by an active (enabled) instance.
    """
    used_db_names = {inst["database"] for inst in config["instances"].values()}
    return {
        name: conf
        for name, conf in config["databases"].items()
        if conf.get("create_container", True) and name in used_db_names
    }


def get_odoo_minor(odoo_version):
    """Extract the minor version number from odoo_version string."""
    if odoo_version == "master":
        return "master"
    return odoo_version.split(".")[0]
