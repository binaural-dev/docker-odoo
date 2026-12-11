"""Dispatch: maps argparse args to action functions.

The same dispatch table is used by both ``./odoo`` and ``./odoo tui``.
The function takes a :class:`odoo_cli.core.Runner`, a parsed argparse
namespace, and the loaded config; it returns the process exit code.

Why a separate dispatch module?
-------------------------------
The dispatch is the "wiring" between argparse (which subcommand did
the user pick?) and the action functions in
:mod:`odoo_cli.core.actions`. Keeping it in its own module:

  * Makes the same dispatch reusable from the TUI (when the TUI
    invokes an action through a ``TextualRunner`` instead of the
    CLI's argparse flow).
  * Makes the test surface small: a test can call
    ``dispatch(runner, args, config)`` and assert on the runner's
    recorded calls.

Note on the special ``tui`` action
---------------------------------
The ``tui`` action does NOT call into :mod:`odoo_cli.core.actions`.
It launches the Textual app directly via :mod:`tui.__main__`. This
is a deliberate split: the TUI is its own program; the ``./odoo tui``
subcommand is a thin entry point.
"""

from __future__ import annotations

import os
import subprocess
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from argparse import Namespace

    from odoo_cli.core.runner import Runner

from odoo_cli.core.actions.access import (
    list_containers,
    psql_connect,
    run_bash,
    run_shell,
    show_logs,
)
from odoo_cli.core.actions.hosts import (
    hosts_apply,
    hosts_dry_run,
    hosts_show,
    hosts_status,
)
from odoo_cli.core.actions.lifecycle import (
    build_odoo,
    fix_filestore,
    remove_odoo,
    restart_odoo,
    start_odoo,
    stop_odoo,
)
from odoo_cli.core.actions.maintenance import (
    init_addons,
    submodule_status,
    sync,
    update_tags,
    update_tags_bulk,
)
from odoo_cli.core.actions.instance_config import configure_instance
from odoo_cli.core.actions.instance_state import set_instances_enabled
from odoo_cli.core.actions.modules import reset_password, update
from odoo_cli.core.actions.postgres import (
    provision_instances,
    psql_connect_all,
    psql_remove_database,
)
from odoo_cli.core.actions.testing import run_tests, translate_module_path_tokens
from odoo_cli.core.prompts import (
    prompt_for_branch,
    prompt_for_bulk_branch_origin,
    prompt_for_bulk_instances,
    prompt_for_bulk_projects,
    prompt_for_database,
    prompt_for_instance,
    prompt_for_modules,
    prompt_for_odoo_version,
    prompt_for_project,
    prompt_for_repos,
    prompt_for_test_modules,
    prompt_for_user,
)


# ============================================================
# Subcommand table
# ============================================================


# Subcommands that accept a positional instance argument (with the
# usual "leave it empty to mean all instances" semantics). The
# dispatch resolves ``args.instance`` to a concrete name before
# calling the action.
_INSTANCE_AWARE_ACTIONS = {
    "start", "stop", "restart", "logs", "remove",
    "fix-files", "init", "bash", "psql", "pw", "update", "test",
}


def _check_enabled_instance(runner: "Runner", config: dict, base_path: str, instance: str) -> None:
    """Stop with the cause and the fix when ``instance`` isn't among the
    enabled ones, instead of a KeyError deep inside the action."""
    if instance in config["instances"]:
        return
    from generators.config_loader import load_full_config

    if instance in load_full_config(base_path)["instances"]:
        runner.error(
            f"Error: '{instance}' está deshabilitada en instances.json. "
            f"Actívala con './odoo enable {instance}' y vuelve a correr el comando."
        )
    else:
        runner.error(
            f"Error: instancia '{instance}' no existe en instances.json. "
            f"Habilitadas: {', '.join(sorted(config['instances'])) or 'ninguna'}"
        )
    sys.exit(1)


def _resolve_instance(runner: "Runner", config: dict, args: "Namespace") -> str | None:
    """Pick the instance for ``args.action``.

    Mirrors the legacy CLI's behaviour:

      * If the user already passed ``args.instance``, use it.
      * For ``pw -d <dbname>``, search the instances whose container
        has that DB; with one match, use it silently; with multiple,
        ask the user which one.
      * Otherwise, prompt for an instance (using the action's
        ``allow_all`` set inside :func:`prompt_for_instance`).
    """
    if getattr(args, "instance", None) is not None:
        return args.instance

    if args.action == "pw" and getattr(args, "d", None):
        from odoo_cli.core.instance import find_instances_with_db

        candidatas = find_instances_with_db(config, args.d)
        if len(candidatas) == 1:
            runner.info(
                f"\nℹ La base de datos '{args.d}' solo existe en "
                f"la instancia '{candidatas[0]}'. Usando esa.\n"
            )
            return candidatas[0]
        if len(candidatas) > 1:
            from odoo_cli.core.prompts import prompt_selection

            options = [(name, name) for name in candidatas]
            runner.info(
                f"\nLa base de datos '{args.d}' existe en varias "
                f"instancias. Selecciona una:"
            )
            return prompt_selection(
                runner,
                options,
                f"Selecciona instancia que contiene '{args.d}'",
            )

    return prompt_for_instance(runner, config, args.action)


# ============================================================
# Public entry point
# ============================================================


def dispatch(
    runner: "Runner", args: "Namespace", config: dict, base_path: str
) -> int:
    """Run the action selected by ``args.action``.

    Returns the process exit code. ``0`` means success; any non-zero
    return is the action's own signal (mostly via
    :func:`sys.exit` for the failure-summary cases).

    ``base_path`` is the project root (``./odoo``'s ``BASE_PATH``).
    It's used for the few actions that need to chdir into a custom
    repo (``sync``) or run a sibling script (``new``).
    """
    # Special: the TUI launches a different program entirely.
    if args.action == "tui":
        from tui.__main__ import main as tui_main

        # ``tui_main()`` reads ``sys.argv`` itself. We're being called
        # from inside ``./odoo``'s ``main()``, so ``sys.argv`` is
        # ``["./odoo", "tui", ...]`` — we must strip the leading
        # ``["./odoo", "tui"]`` before handing control over, otherwise
        # the TUI's argparse will reject the positional ``tui``.
        import sys as _sys
        saved_argv = _sys.argv
        _sys.argv = [saved_argv[0]] + [
            a for a in saved_argv[1:] if a != "tui"
        ]
        try:
            return tui_main()
        finally:
            _sys.argv = saved_argv

    # Subcommands that need an instance resolved first.
    # psql --ps (con o sin 'remove') no usa instancia: psql_connect_all() /
    # psql_remove_database() resuelven servicio y base por su cuenta.
    _skip_instance = args.action == "psql" and getattr(args, "ps", False)

    if args.action in _INSTANCE_AWARE_ACTIONS and not _skip_instance:
        args.instance = _resolve_instance(runner, config, args)
        # "all" (update) and "remove" (psql remove <instance>) are keywords,
        # not instance names.
        if args.instance and args.instance not in ("all", "remove"):
            _check_enabled_instance(runner, config, base_path, args.instance)

    if args.action == "build":
        build_odoo(
            runner, config, args.no_cache,
            no_confirm=getattr(args, "no_confirm", False),
        )

    elif args.action == "start":
        start_odoo(runner, config, args.instance)

    elif args.action == "stop":
        stop_odoo(runner, config, args.instance)

    elif args.action == "restart":
        restart_odoo(runner, config, args.instance)

    elif args.action == "bash":
        run_bash(runner, config, args.instance)

    elif args.action == "shell":
        # Deliberately NOT in _INSTANCE_AWARE_ACTIONS: the leading
        # positional is ambiguous between "instance" and the first
        # token of the delegated subcommand (e.g. "search"). Resolve
        # that ambiguity here, same as the legacy CLI did, before
        # falling back to the generic instance prompt.
        shell_args = list(args.args)
        instance = args.instance
        if instance is not None and instance not in config["instances"]:
            shell_args.insert(0, instance)
            instance = None
        if instance is None:
            instance = prompt_for_instance(runner, config, "shell")

        # `-d <db>` after the instance falls into REMAINDER; pull it
        # out here so we don't ask for the database twice (the script
        # also accepts it).
        shell_db = args.shell_db
        filtered_args = []
        skip_next = False
        for i, token in enumerate(shell_args):
            if skip_next:
                skip_next = False
                continue
            if token in ("-d", "--db") and i + 1 < len(shell_args):
                shell_db = shell_db or shell_args[i + 1]
                skip_next = True
                continue
            if token.startswith("--db=") or token.startswith("-d="):
                shell_db = shell_db or token.split("=", 1)[1]
                continue
            filtered_args.append(token)
        shell_args = filtered_args
        if shell_db is None:
            shell_db = prompt_for_database(runner, config, instance)

        return run_shell(
            runner, base_path, instance, shell_db, args.shell_user, shell_args
        )

    elif args.action == "logs":
        show_logs(runner, config, args.instance)

    elif args.action == "list":
        list_containers(runner, config)

    elif args.action == "remove":
        mode = getattr(args, "remove_mode", None)
        if mode and not args.instance:
            runner.error("Error: --full y --dbs requieren una instancia.")
            sys.exit(1)
        remove_odoo(runner, config, args.instance, mode)

    elif args.action == "fix-files":
        fix_filestore(runner, config, args.instance)

    elif args.action == "psql":
        # El primer posicional es ambiguo entre instancia y el subcomando
        # 'remove' (ver el subparser de psql en ./odoo).
        if args.instance == "remove":
            psql_remove_database(
                runner, config, getattr(args, "remove_instance", None),
                getattr(args, "d", None), getattr(args, "ps", False),
            )
        elif getattr(args, "remove_instance", None) is not None:
            runner.error(f"Error: argumento inesperado '{args.remove_instance}'.")
            sys.exit(1)
        elif getattr(args, "ps", False):
            psql_connect_all(runner, config)
        else:
            if getattr(args, "d", None) is None:
                args.d = prompt_for_database(runner, config, args.instance)
            psql_connect(runner, config, args.instance, args.d)

    elif args.action == "pw":
        if getattr(args, "d", None) is None:
            args.d = prompt_for_database(runner, config, args.instance)
        if getattr(args, "l", None) is None:
            args.l = prompt_for_user(runner, config, args.instance, args.d)
        reset_password(
            runner, config, args.instance, args.d, args.l, args.password
        )

    elif args.action == "provision-role":
        # Not in _INSTANCE_AWARE_ACTIONS: it takes several instances. Without
        # one, a multi-select over the enabled instances; provision_instances
        # still asks before touching Postgres, so the menu alone can't
        # rewrite ownership by accident.
        if args.instance:
            names = [n.strip() for n in args.instance.split(",") if n.strip()]
        else:
            names = prompt_for_bulk_instances(runner, config, "aprovisionar")
        provision_instances(
            runner, config, names, base_path,
            generate_credentials=getattr(args, "generate_credentials", False),
            force=getattr(args, "force", False),
        )

    elif args.action == "update":
        if args.instance is None:
            args.instance = prompt_for_instance(runner, config, "update")
        if getattr(args, "d", None) is None:
            args.d = prompt_for_database(
                runner, config, args.instance, allow_all=True
            )
        if getattr(args, "m", None) is None:
            # The picker returns "all" when nothing is selected (just
            # hit Enter), so the fast click-odoo-update path stays one
            # keypress away while the per-module choice is still there.
            args.m = prompt_for_modules(runner, config, args.instance)
        update(
            runner, config, args.instance, args.d, args.m,
            force_all=getattr(args, "force", False),
        )

    elif args.action == "init":
        init_addons(runner, config, args.instance)

    elif args.action == "test":
        if getattr(args, "module", None) is None:
            args.module = prompt_for_test_modules(runner, config, args.instance)
        else:
            args.module = translate_module_path_tokens(args.module, base_path)
        run_tests(runner, config, base_path, args.instance, args)

    elif args.action == "sync":
        if getattr(args, "r", None) is None:
            args.r = prompt_for_repos(runner)
        if getattr(args, "b", None) is None:
            args.b = prompt_for_branch(
                runner, args.r if isinstance(args.r, str) else None
            )
        sync(runner, args.r, args.b, show=args.v)

    elif args.action == "update-tags":
        if getattr(args, "proyecto", None) is None:
            args.proyecto = prompt_for_project(runner)
        update_tags(
            runner,
            args.proyecto,
            args.branch_origin,
            args.submodulo,
            args.tag,
            show=args.v,
        )

    elif args.action == "update-tags-bulk":
        # Bumping a submodule tag is a git-only operation on
        # src/custom/<project> — it has nothing to do with whether an
        # instance's Docker container is enabled locally. `config`
        # here is already filtered by `enabled` (for the docker/build
        # actions), so this reloads the FULL instances.json instead,
        # same as the TUI's enable/disable toggle does — otherwise a
        # client with `enabled: false` would silently never show up
        # as a version/project option, even though its repo under
        # src/custom/ is exactly as real as any enabled one.
        from generators.config_loader import load_full_config

        full_config = load_full_config(base_path)
        if getattr(args, "odoo_version", None) is None:
            args.odoo_version = prompt_for_odoo_version(runner, full_config)
        if getattr(args, "projects", None) is None:
            args.projects = prompt_for_bulk_projects(
                runner, full_config, args.odoo_version
            )
        else:
            args.projects = [p.strip() for p in args.projects.split(",") if p.strip()]
        if getattr(args, "branch_origin", None) is None:
            args.branch_origin = prompt_for_bulk_branch_origin(runner)
        update_tags_bulk(
            runner,
            args.odoo_version,
            args.projects,
            args.submodulo,
            args.tag,
            args.branch_origin,
            show=args.v,
        )

    elif args.action == "config":
        # Over the FULL config: a disabled instance can be configured too
        # (e.g. marked as production before enabling it).
        from generators.config_loader import load_full_config

        if getattr(args, "instance", None) is None:
            args.instance = prompt_for_instance(
                runner, load_full_config(base_path), "config"
            )
        configure_instance(
            runner, base_path, args.instance,
            mode=getattr(args, "mode", None),
            profile=getattr(args, "profile", None),
        )

    elif args.action in ("enable", "disable"):
        # Not in _INSTANCE_AWARE_ACTIONS: that resolution path prompts
        # over `config`, which load_config() already filtered down to
        # enabled instances only — exactly the ones "enable" needs to
        # reach. Reload unfiltered, same as update-tags-bulk does.
        from generators.config_loader import load_full_config

        if getattr(args, "instances", None):
            targets = [n.strip() for n in args.instances.split(",") if n.strip()]
        else:
            full_config = load_full_config(base_path)
            targets = prompt_for_bulk_instances(runner, full_config, args.action)
        set_instances_enabled(
            runner, base_path, targets, enabled=(args.action == "enable")
        )

    elif args.action == "submodule-status":
        refs = args.ref.split(",") if args.ref else None
        submodule_status(runner, args.proyecto, refs)

    elif args.action == "validate-instances":
        runner.info("\n✅ El archivo instances.json es válido.\n")

    elif args.action == "hosts":
        hosts_mode = getattr(args, "hosts_mode", "status")
        if hosts_mode == "status":
            hosts_status(runner, config)
        elif hosts_mode == "show":
            hosts_show(runner, config)
        elif hosts_mode == "apply":
            return hosts_apply(runner, config)
        elif hosts_mode == "dry-run":
            hosts_dry_run(runner, config)
        else:
            runner.error(f"Modo de hosts desconocido: {hosts_mode!r}")
            return 2

    elif args.action == "new":
        cmd = [
            sys.executable,
            os.path.join(base_path, "scripts", "create_instance.py"),
        ]
        if getattr(args, "name", None):
            cmd.append(args.name)
        if getattr(args, "repo", None):
            cmd.append(args.repo)
        if getattr(args, "branch", None):
            cmd.append(args.branch)
        if getattr(args, "version", None):
            cmd.append(args.version)
        subprocess.run(cmd)

    else:
        runner.error(f"Acción desconocida: {args.action!r}")
        return 2

    return 0


__all__ = ["dispatch", "_INSTANCE_AWARE_ACTIONS"]
