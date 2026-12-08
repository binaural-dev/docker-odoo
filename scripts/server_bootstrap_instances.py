#!/usr/bin/env python3
"""Upsert the instances of a server environment into instances.json.

Called by ``scripts/server-bootstrap`` once the client repos are cloned. It
only adds or refreshes what it owns (one Postgres service and one instance
per client repo, plus the nginx/mailhog host ports); anything else already in
instances.json is left alone, so re-running it is safe.

Usage::

    server_bootstrap_instances.py --base DIR --port-base 8070 \
        --nginx-http-port 80 --mailhog-port 8025 \
        --pg-profile postgresql.small.conf \
        --repo 17.0:client --repo 19.0:client-19
"""

import argparse
import configparser
import copy
import json
import os
import sys

RESOURCES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".resources")
sys.path.insert(0, os.path.abspath(RESOURCES))

from generators.config_loader import (  # noqa: E402
    _strip_json_comments,
    generate_db_password,
)

# Postgres engine per Odoo version (same pairing as the reference setup).
POSTGRES_BY_ODOO = {"14.0": 12, "15.0": 14, "16.0": 15, "17.0": 16, "18.0": 17, "19.0": 18}
DEFAULT_POSTGRES = 18


def parse_repo(spec):
    version, sep, repo = spec.partition(":")
    if not sep or not version or not repo:
        raise ValueError(f"--repo espera VERSION:REPO (ej. 17.0:cliente), no {spec!r}")
    return version, repo


def load_base(base):
    """instances.json if present, else the example template without its
    sample instances/databases."""
    path = os.path.join(base, "instances.json")
    if os.path.exists(path):
        with open(path) as f:
            return json.loads(_strip_json_comments(f.read())), False
    with open(os.path.join(base, "instances.example.jsonc")) as f:
        data = json.loads(_strip_json_comments(f.read()))
    data["databases"] = {}
    data["instances"] = {}
    data.setdefault("pgadmin", {})["enabled"] = False
    return data, True


def addons_for(base, repo, version):
    """Enterprise of the version, the repo, its client_addons and every
    submodule path declared in .gitmodules."""
    repo_rel = f"src/custom/{repo}"
    repo_abs = os.path.join(base, repo_rel)
    addons = [f"src/enterprise_v{version.split('.')[0]}", repo_rel]
    if os.path.isdir(os.path.join(repo_abs, "client_addons")):
        addons.append(f"{repo_rel}/client_addons")
    gitmodules = os.path.join(repo_abs, ".gitmodules")
    if os.path.exists(gitmodules):
        parser = configparser.ConfigParser()
        parser.read(gitmodules)
        for section in parser.sections():
            sub_path = parser[section].get("path", "").strip()
            if sub_path:
                addons.append(f"{repo_rel}/{sub_path}")
    return addons


def parse_legacy_env(path):
    """Read the .env of the old single-instance layout (KEY=value, inline
    ``#`` comments). Values are taken raw: passwords may contain quotes or
    commas."""
    values = {}
    if not path or not os.path.exists(path):
        return values
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            values[key.strip()] = value.split(" #", 1)[0].strip()
    return values


def legacy_settings(env):
    """What the old instance had that the new one must keep: the port people
    already use, the master password, workers and cron threads."""
    def as_int(key):
        try:
            return int(env[key])
        except (KeyError, ValueError):
            return None

    return {
        "version": env.get("ODOO_VERSION"),
        "port": as_int("EXTERNAL_PORT_ODOO"),
        "admin_password": env.get("ADMIN_PASSWORD") or None,
        "workers": as_int("WORKERS"),
        "max_cron_threads": as_int("MAX_CRON_THREADS"),
    }


def ensure_odoo_config(data, version):
    name = f"{version}_full"
    configs = data.setdefault("odoo_configs", {})
    if name not in configs:
        template = next((c for k, c in configs.items() if k.endswith("_full")), None)
        if template is None:
            raise ValueError(f"No hay ningún perfil '*_full' en odoo_configs para copiar a '{name}'")
        configs[name] = copy.deepcopy(template)
    return name


def upsert(data, base, repos, port_base, nginx_http_port, mailhog_port, pg_profile,
           fresh=False, legacy=None):
    """Mutate ``data`` in place; return a list of human-readable changes.

    Host ports already in instances.json (instances, ``nginx.http_port``,
    and mailhog unless the file is ``fresh``) are never overwritten.

    ``legacy`` (see :func:`legacy_settings`) only shapes instances created
    in this run: the one on the legacy Odoo version keeps its port, workers
    and cron threads, the rest take the following ports, and all of them
    get the legacy master password (a generated one when there is none —
    the template's "admin" is not acceptable on a server).
    """
    legacy = legacy or {}
    if legacy.get("port"):
        port_base = legacy["port"] + 1
    admin_password = legacy.get("admin_password") or generate_db_password()
    changes = []
    instances = data.setdefault("instances", {})
    databases = data.setdefault("databases", {})
    used_ports = {i.get("external_port") for i in instances.values()}
    # The validator wants every service on its own port even when it is not
    # published to the host.
    used_db_ports = {d.get("port") for d in databases.values()}
    next_db_port = 5432

    next_port = port_base
    for version, repo in repos:
        # Not named like the instance: both would get a "<name>-data" volume.
        db_key = f"{repo}-pg"
        if (repo in databases and db_key not in databases
                and instances.get(repo, {}).get("database") == repo):
            databases[db_key] = databases.pop(repo)
            instances[repo]["database"] = db_key
            changes.append(f"base de datos '{repo}' renombrada a '{db_key}'")
        if db_key not in databases:
            while next_db_port in used_db_ports:
                next_db_port += 1
            used_db_ports.add(next_db_port)
            databases[db_key] = {
                "postgres_version": POSTGRES_BY_ODOO.get(version, DEFAULT_POSTGRES),
                "port": next_db_port,
                "expose_host_port": False,
                "user": "odoo",
                "password": generate_db_password(),
                "bootstrap_user": "odoo_bootstrap",
                "bootstrap_password": generate_db_password(),
                "config": pg_profile,
            }
            changes.append(f"base de datos '{db_key}' (Postgres {databases[db_key]['postgres_version']})")

        addons = addons_for(base, repo, version)
        inst = instances.get(repo)
        if inst is None:
            overwrite = {"addons": addons, "admin_password": admin_password}
            is_legacy = version == legacy.get("version")
            if is_legacy and legacy.get("port") and legacy["port"] not in used_ports:
                port = legacy["port"]
            else:
                while next_port in used_ports:
                    next_port += 1
                port = next_port
            if is_legacy:
                for key in ("workers", "max_cron_threads"):
                    if legacy.get(key) is not None:
                        overwrite[key] = legacy[key]
            inst = instances[repo] = {
                "enabled": True,
                "odoo_version": version,
                "external_port": port,
                "database": db_key,
                "odoo_config": ensure_odoo_config(data, version),
                "production": False,
                "overwrite_odoo_config": overwrite,
            }
            used_ports.add(port)
            origin = " (el de la instalación vieja)" if port == legacy.get("port") else ""
            changes.append(f"instancia '{repo}' ({version}) en el puerto {port}{origin}")
        else:
            if inst.get("odoo_version") != version:
                raise ValueError(
                    f"La instancia '{repo}' ya existe con Odoo {inst.get('odoo_version')}, "
                    f"no {version}. Revisá --repo o instances.json."
                )
            overwrite = inst.setdefault("overwrite_odoo_config", {})
            if overwrite.get("addons") != addons:
                overwrite["addons"] = addons
                changes.append(f"addons de '{repo}' actualizados")

    if "http_port" not in data.get("nginx", {}):
        data.setdefault("nginx", {})["http_port"] = nginx_http_port
        changes.append(
            f"nginx.http_port = {nginx_http_port}" if nginx_http_port
            else "nginx.http_port = null (el :80 del host no se publica)"
        )
    mailhog = data.get("mailhog", {})
    if fresh and mailhog.get("enabled", False) and mailhog.get("http_port") != mailhog_port:
        mailhog["http_port"] = mailhog_port
        changes.append(f"mailhog.http_port = {mailhog_port}")
    return changes


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", required=True)
    parser.add_argument("--repo", action="append", required=True)
    parser.add_argument("--port-base", type=int, required=True)
    parser.add_argument("--nginx-http-port", default="80",
                        help="puerto del host para nginx:80, o 'null' para no publicarlo")
    parser.add_argument("--mailhog-port", type=int, default=8025)
    parser.add_argument("--pg-profile", default="postgresql.small.conf")
    parser.add_argument("--legacy-env", help=".env de la instalación vieja, si la hubo")
    args = parser.parse_args(argv)

    try:
        repos = [parse_repo(r) for r in args.repo]
        http_port = None if args.nginx_http_port in ("null", "none", "") else int(args.nginx_http_port)
        data, fresh = load_base(args.base)
        changes = upsert(
            data, args.base, repos, args.port_base, http_port,
            args.mailhog_port, args.pg_profile, fresh,
            legacy_settings(parse_legacy_env(args.legacy_env)),
        )
    except (ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    path = os.path.join(args.base, "instances.json")
    with open(path, "w") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    os.chmod(path, 0o600)

    origin = "creado desde instances.example.jsonc" if fresh else "actualizado"
    print(f"instances.json {origin}:")
    for change in changes or ["sin cambios"]:
        print(f"  - {change}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
