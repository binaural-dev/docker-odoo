#!/usr/bin/env python3
import json
import re
import secrets
import shutil
import string
import sys
import os
import subprocess
import time
from pathlib import Path

BASE_PATH = Path(__file__).resolve().parent.parent
INSTANCES_FILE = BASE_PATH / "instances.json"
CUSTOM_DIR = BASE_PATH / "src" / "custom"

sys.path.insert(0, str(BASE_PATH / ".resources"))
from generators.config_loader import _strip_json_comments  # noqa: E402

# El nombre termina en el servicio/contenedor 'odoo-<nombre>' de docker compose y
# en la carpeta src/custom/<nombre>: tiene que ser un nombre de contenedor valido
# (un '\' o un espacio colado por el terminal rompia la instancia entera).
INSTANCE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def is_valid_instance_name(name):
    return bool(INSTANCE_NAME_RE.match(name))


def print_invalid_name_error(name):
    print(f"❌ Error: El nombre de instancia {name!r} no es válido.")
    print(
        "💡 Usa solo letras, números, '_', '-' o '.', empezando por letra o número "
        "(ej. proalca, 17_proalca_bs)."
    )


def get_used_ports(data):
    return [
        inst["external_port"]
        for inst in data.get("instances", {}).values()
        if "external_port" in inst
    ]


def get_suggested_port(used_ports):
    return max(used_ports) + 1 if used_ports else 8069


def dedicated_role_name(name):
    """Postgres role for the instance. provision-role interpolates it into SQL
    unquoted, so it must be a plain identifier: lowercase alnum + underscores."""
    return "app_" + re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def generate_db_password(length=24):
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def build_instance_entry(
    data, name, odoo_version, port, database_name, odoo_config, addons_list
):
    """Build the instances.json entry, always with a dedicated role
    (db_user/db_password) and a specific db_filter. The config validator only
    requires them once the Postgres service is shared (ir.cron ignores dbfilter,
    so only a per-instance role actually isolates its databases), but assigning
    them from the start keeps the first instance of a service from blocking
    './odoo build' for the whole group when a second one joins it."""
    role = dedicated_role_name(name)
    taken = {
        inst.get("db_user")
        for inst in data.get("instances", {}).values()
        if inst.get("database") == database_name
    }
    taken.add(data.get("databases", {}).get(database_name, {}).get("user"))
    if role in taken:
        raise ValueError(
            f"El rol '{role}' ya lo usa otra instancia o el servicio "
            f"'{database_name}'. Elegí otro nombre de instancia."
        )

    return {
        "enabled": True,
        "odoo_version": odoo_version,
        "external_port": port,
        "database": database_name,
        "odoo_config": odoo_config,
        "overwrite_odoo_config": {
            "addons": addons_list,
            "db_filter": f"^{re.escape(name)}",
        },
        "db_user": role,
        "db_password": generate_db_password(),
    }


# Cada instalación nombra distinto sus odoo_configs, servicios de Postgres y
# carpetas enterprise (ej. '19.0_full' / 'v19' / 'src/enterprise_v19' en una PC,
# '17.0_default' / 'pg16' / 'src/enterprise-17' en otra). En vez de fijar una
# convención, se prueban las conocidas, luego lo que ya usan las instancias de
# la misma versión, y como último recurso se pregunta.


def _major(odoo_version):
    return odoo_version.split(".")[0]


def _same_major_instances(data, odoo_version):
    major = _major(odoo_version)
    return [
        inst for inst in data.get("instances", {}).values()
        if _major(str(inst.get("odoo_version", ""))) == major
    ]


def _most_common(values):
    values = [v for v in values if v]
    return max(set(values), key=values.count) if values else None


def resolve_odoo_config(data, odoo_version, ask=None):
    """Nombre del odoo_config para la versión, o None si no hay ninguno."""
    available = list(data.get("odoo_configs", {}))
    for candidate in (f"{odoo_version}_full", f"{odoo_version}_default", odoo_version):
        if candidate in available:
            return candidate
    used = _most_common(
        [i.get("odoo_config") for i in _same_major_instances(data, odoo_version)]
    )
    if used in available:
        return used
    if "default" in available:
        return "default"
    if len(available) == 1:
        return available[0]
    if available and ask:
        return ask("⚙️  Selecciona el odoo_config", available)
    return None


def resolve_database(data, odoo_version, ask=None):
    """Servicio de Postgres (clave de 'databases') para la versión, o None."""
    available = list(data.get("databases", {}))
    major = _major(odoo_version)
    for candidate in (f"v{major}", f"pg{major}", f"v{odoo_version}"):
        if candidate in available:
            return candidate
    used = _most_common(
        [i.get("database") for i in _same_major_instances(data, odoo_version)]
    )
    if used in available:
        return used
    if len(available) == 1:
        return available[0]
    if available and ask:
        return ask("🐘 Selecciona el servicio de Postgres", available)
    return None


def resolve_enterprise_folder(data, odoo_version, base_path=BASE_PATH):
    """Ruta relativa de la carpeta enterprise para la versión, o None."""
    major = _major(odoo_version)
    for candidate in (
        f"src/enterprise_v{major}",
        f"src/enterprise_{major}",
        f"src/enterprise-{major}",
        f"src/enterprise{major}",
    ):
        if (base_path / candidate).is_dir():
            return candidate
    for inst in _same_major_instances(data, odoo_version):
        for addon in inst.get("overwrite_odoo_config", {}).get("addons", []):
            if "enterprise" in str(addon) and (base_path / addon).is_dir():
                return addon
    if (base_path / "src/enterprise").is_dir():
        return "src/enterprise"
    return None


def _ask_from_list(prompt_text, values):
    return interactive_menu(
        prompt_text, [(i, v, v) for i, v in enumerate(values, start=1)]
    )


COMPOSE_FILE = "docker-compose.generated.yml"


def _db_service(database_name):
    return f"db-{database_name}"


def start_db_service(database_name, db_user, timeout=60):
    """Levanta solo el Postgres del servicio y espera a que acepte conexiones.

    'provision-role' hace docker exec contra ese contenedor, y 'build' no
    levanta nada: sin esto, con Postgres apagado, provision-role fallaba
    siempre al crear una instancia nueva."""
    service = _db_service(database_name)
    subprocess.run(
        ["docker", "compose", "-f", COMPOSE_FILE, "up", "-d", service],
        cwd=BASE_PATH, check=True,
    )
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        ready = subprocess.run(
            ["docker", "compose", "-f", COMPOSE_FILE, "exec", "-T", service,
             "pg_isready", "-q", "-U", db_user, "-d", "postgres"],
            cwd=BASE_PATH, capture_output=True,
        )
        if ready.returncode == 0:
            return True
        time.sleep(1)
    return False


def role_can_login(database_name, db_conf, role):
    """True/False si el rol existe y puede loguear; None si no se pudo
    consultar (servicio externo, contenedor caído...).

    Se verifica en Postgres en vez de confiar en el exit code de
    provision-role: si el operador cancela la confirmación, sale con 0."""
    result = subprocess.run(
        ["docker", "compose", "-f", COMPOSE_FILE, "exec", "-T",
         "-e", f"PGPASSWORD={db_conf.get('password', '')}",
         _db_service(database_name),
         "psql", "-U", db_conf.get("user", "odoo"), "-d", "postgres", "-tAc",
         f"SELECT rolcanlogin FROM pg_roles WHERE rolname = '{role}'"],
        cwd=BASE_PATH, capture_output=True, text=True,
    )
    if result.returncode != 0:
        return None
    return result.stdout.strip() == "t"


def provision_dedicated_role(name, database_name, db_conf, role):
    """Corre provision-role con Postgres levantado y confirma que el rol
    quedó creado. Devuelve True solo si se pudo verificar."""
    if db_conf.get("create_container", True):
        print(f"\n>> Levantando Postgres ({_db_service(database_name)})")
        if not start_db_service(database_name, db_conf.get("user", "odoo")):
            print(f"❌ {_db_service(database_name)} no respondió a tiempo.")
            return False

    print(f"\n>> Ejecutando: ./odoo provision-role {name}")
    result = subprocess.run(["./odoo", "provision-role", name], cwd=BASE_PATH)

    can_login = role_can_login(database_name, db_conf, role)
    if can_login is None:
        # No se pudo consultar (p. ej. Postgres externo): queda el exit code.
        return result.returncode == 0
    return can_login


def interactive_menu(prompt_text, options_list):
    """
    Muestra un menú interactivo. options_list es una lista de tuplas (numero, texto, valor_retorno).
    """

    def fallback_prompt():
        print(f"\n{prompt_text}")
        for num, text, _ in options_list:
            print(f"  {num}) {text}")
        while True:
            choice = input("Opción: ").strip()
            for num, text, val in options_list:
                if str(num) == choice:
                    return val
            print("❌ Opción inválida.")

    if not sys.stdin.isatty():
        return fallback_prompt()

    try:
        import tty
        import termios
    except ImportError:
        return fallback_prompt()

    def getch():
        fd = sys.stdin.fileno()
        try:
            old_settings = termios.tcgetattr(fd)
        except Exception:
            return sys.stdin.read(1)
        try:
            tty.setraw(fd)
            ch = sys.stdin.read(1)
            if ch == "\x1b":
                ch += sys.stdin.read(2)
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
        return ch

    current_idx = 0
    input_buffer = ""
    lines_to_clear = len(options_list)

    print(f"\n{prompt_text} (Usa las flechas, números y Enter para confirmar):")

    def render_menu():
        sys.stdout.write("\r")
        for i, (num, text, _) in enumerate(options_list):
            prefix = "❯ " if i == current_idx else "  "
            if i == current_idx:
                sys.stdout.write(f"\033[92m{prefix}{num}. {text}\033[0m\033[K\n")
            else:
                sys.stdout.write(f"{prefix}{num}. {text}\033[K\n")
        sys.stdout.write(f"Opción [ {input_buffer} ]: \033[K")
        sys.stdout.flush()

    sys.stdout.write("\033[?25l")
    try:
        render_menu()
        while True:
            ch = getch()
            if ch == "\x03":  # Ctrl+C
                raise KeyboardInterrupt
            elif ch in ("\r", "\n"):
                sys.stdout.write("\n")
                break
            elif ch == "\x1b[A":  # Arriba
                current_idx = (current_idx - 1) % len(options_list)
                input_buffer = ""
            elif ch == "\x1b[B":  #s Abajo
                current_idx = (current_idx + 1) % len(options_list)
                input_buffer = ""
            elif ch in ("\x7f", "\b"):  # Backspace
                input_buffer = input_buffer[:-1]
            elif len(ch) == 1 and ch.isdigit():
                input_buffer += ch
                try:
                    num_val = int(input_buffer)
                    for i, (num, text, _) in enumerate(options_list):
                        if num == num_val:
                            current_idx = i
                            break
                except ValueError:
                    pass

            sys.stdout.write(f"\033[{lines_to_clear}F")
            render_menu()

    except Exception:
        sys.stdout.write("\033[?25h\nOperación cancelada.\n")
        sys.exit(0)
    finally:
        sys.stdout.write("\033[?25h")

    return options_list[current_idx][2]


def is_ssh_url(url):
    return url.startswith("git@") or url.startswith("ssh://")


def create_instance(name, repo_url, branch, odoo_version):
    if not is_valid_instance_name(name):
        print_invalid_name_error(name)
        sys.exit(1)

    if not is_ssh_url(repo_url):
        print(
            "❌ Error: La URL del repositorio debe ser SSH (debe empezar con 'git@' o 'ssh://')."
        )
        print("💡 Ejemplo válido: git@github.com:usuario/repo.git")
        print(
            "💡 Las URLs que empiezan con 'http://' o 'https://' no están permitidas."
        )
        sys.exit(1)

    if not INSTANCES_FILE.exists():
        print("Error: instances.json no encontrado.")
        sys.exit(1)

    with open(INSTANCES_FILE, "r") as f:
        raw = f.read()
    # instances.json puede venir de instances.example.jsonc con comentarios //.
    stripped = _strip_json_comments(raw)
    had_comments = stripped != raw
    data = json.loads(stripped)

    if name in data.get("instances", {}):
        print(f"Error: La instancia '{name}' ya existe en instances.json.")
        sys.exit(1)

    repo_path = CUSTOM_DIR / name
    if repo_path.exists():
        print(f"Advertencia: El directorio {repo_path} ya existe. Saltando clone.")
    else:
        print(f"Clonando repositorio {repo_url} (rama: {branch}) en {repo_path}...")
        try:
            subprocess.run(
                ["git", "clone", "-b", branch, repo_url, str(repo_path)], check=True
            )

            print(f"Inicializando submódulos para {name}...")
            subprocess.run(
                ["git", "submodule", "update", "--init", "--recursive"],
                cwd=str(repo_path),
                check=True,
            )
        except subprocess.CalledProcessError:
            print(
                "❌ Error al clonar el repositorio o sus submódulos. Verifica la URL, permisos de acceso o problemas de conexión."
            )
            print("Limpiando directorio incompleto...")

            if repo_path.exists():
                shutil.rmtree(repo_path)
            sys.exit(1)

    used_ports = get_used_ports(data)
    suggested_port = get_suggested_port(used_ports)

    while True:
        try:
            port_input = input(
                f"\nIngresa el puerto externo para la instancia [Sugerido: {suggested_port}]: "
            ).strip()
            if not port_input:
                next_port = suggested_port
            else:
                next_port = int(port_input)

            if next_port in used_ports:
                print(
                    f"❌ Error: El puerto {next_port} ya está ocupado por otra instancia."
                )
                print(f"💡 Sugerencia: Puedes usar el puerto {suggested_port}")
                continue
            break
        except ValueError:
            print("❌ Error: Por favor ingresa un número de puerto válido.")

    odoo_config = resolve_odoo_config(data, odoo_version, ask=_ask_from_list)
    if not odoo_config:
        print("❌ Error: No hay ninguna configuración en la sección odoo_configs del JSON.")
        sys.exit(1)

    database_name = resolve_database(data, odoo_version, ask=_ask_from_list)
    if not database_name:
        print("❌ Error: No hay ningún servicio en la sección databases del JSON.")
        sys.exit(1)

    print(f"🔧 odoo_config: '{odoo_config}' · Postgres: '{database_name}'")
    for label, chosen in (("odoo_config", odoo_config), ("Postgres", database_name)):
        numbers = re.findall(r"\d+", chosen)
        if numbers and _major(odoo_version) not in numbers:
            print(
                f"⚠️  {label} '{chosen}' parece de otra versión que {odoo_version}: "
                f"no hay uno propio para {odoo_version} en instances.json. "
                f"Revisalo antes de levantar la instancia."
            )

    addons_list = []

    enterprise_folder = resolve_enterprise_folder(data, odoo_version)
    if enterprise_folder:
        addons_list.append(enterprise_folder)
        print(f"🏢 Enterprise: {enterprise_folder}")
    else:
        print(
            f"⚠️  No se encontró carpeta enterprise para {odoo_version} "
            f"(src/enterprise_v{_major(odoo_version)}, src/enterprise_{_major(odoo_version)}, "
            f"src/enterprise-{_major(odoo_version)}, "
            f"src/enterprise); la instancia queda sin enterprise."
        )

    addons_list.append(f"src/custom/{name}")

    # Detectar automáticamente la carpeta client_addons dentro del repo
    client_addons_path = repo_path / "client_addons"
    if client_addons_path.exists() and client_addons_path.is_dir():
        addons_list.append(f"src/custom/{name}/client_addons")
        print(f"🔍 Carpeta client_addons detectada, agregada a la lista de addons.")

    gitmodules_path = repo_path / ".gitmodules"
    if gitmodules_path.exists():
        print(
            f"🔍 Archivo .gitmodules detectado. Extrayendo rutas de submódulos para el JSON..."
        )
        import configparser

        config_parser = configparser.ConfigParser()
        try:
            config_parser.read(gitmodules_path)
            for section in config_parser.sections():
                if "path" in config_parser[section]:
                    sub_path = config_parser[section]["path"]
                    addons_list.append(f"src/custom/{name}/{sub_path}")
        except Exception as e:
            print(
                f"⚠️ Advertencia: No se pudo parsear el .gitmodules automáticamente: {e}"
            )

    if "instances" not in data:
        data["instances"] = {}

    try:
        entry = build_instance_entry(
            data, name, odoo_version, next_port, database_name, odoo_config, addons_list
        )
    except ValueError as e:
        print(f"❌ Error: {e}")
        sys.exit(1)
    data["instances"][name] = entry

    with open(INSTANCES_FILE, "w") as f:
        json.dump(data, f, indent=2)
    if had_comments:
        print(
            "⚠️  instances.json tenía comentarios //: se reescribió como JSON "
            "plano y esos comentarios se perdieron."
        )

    print(
        f"\n✅ Instancia '{name}' creada exitosamente en instances.json con el puerto {next_port}!"
    )
    print(
        f"🔐 Se asignó el rol dedicado '{entry['db_user']}' y db_filter "
        f"'{entry['overwrite_odoo_config']['db_filter']}' en el servicio '{database_name}'."
    )

    steps = "stop -> build -> provision-role -> start"
    # Sin el CLI de docker, './odoo stop' revienta con un traceback de
    # FileNotFoundError: mejor decir qué falta y dejar los pasos a mano.
    if not shutil.which("docker"):
        manual = ["./odoo build", f"./odoo provision-role {name}", f"./odoo start {name}"]
        print(
            "\n⚠️  No se encontró el comando 'docker' en el PATH, así que la "
            "instancia NO se levantó.\n"
            "   Instala o inicia Docker (Docker Desktop, OrbStack, colima...) y luego:\n"
            + "".join(f"     {cmd}\n" for cmd in manual)
        )
        sys.exit(1)

    print(f"\n🚀 Aplicando cambios automáticamente ({steps})...")
    try:
        print(f"\n>> Ejecutando: ./odoo stop {name}")
        subprocess.run(["./odoo", "stop", name], cwd=BASE_PATH, check=True)

        print("\n>> Ejecutando: ./odoo build")
        subprocess.run(["./odoo", "build"], cwd=BASE_PATH, check=True)

        if not provision_dedicated_role(
            name, database_name, data["databases"][database_name], entry["db_user"]
        ):
            # Levantarla sin el rol solo deja a Odoo reintentando contra
            # Postgres con 'password authentication failed' en bucle.
            print(
                f"\n⚠️  No se pudo verificar el rol '{entry['db_user']}' en Postgres, "
                f"así que la instancia NO se levantó.\n"
                f"   La instancia ya está en instances.json; para terminar:\n"
                f"     ./odoo provision-role {name}\n"
                f"     ./odoo start {name}\n"
            )
            sys.exit(1)

        print(f"\n>> Ejecutando: ./odoo start {name}")
        subprocess.run(["./odoo", "start", name], cwd=BASE_PATH, check=True)

        print(
            f"\n🎉 ¡Instancia {name} lista y ejecutándose en http://localhost:{next_port}!\n"
        )
    except subprocess.CalledProcessError as e:
        print(f"\n❌ Error al ejecutar los comandos de Odoo: {e}")
        sys.exit(1)


if __name__ == "__main__":
    print("\n=== Creador de Instancias Odoo ===")
    try:
        name = sys.argv[1] if len(sys.argv) > 1 else ""
        if name and not is_valid_instance_name(name):
            print_invalid_name_error(name)
            sys.exit(1)
        while not name:
            name = input("📦 Ingresa el nombre de la instancia (ej. micliente): ").strip()
            if name and not is_valid_instance_name(name):
                print_invalid_name_error(name)
                name = ""

        repo_url = sys.argv[2] if len(sys.argv) > 2 else ""
        while not repo_url or not is_ssh_url(repo_url):
            if repo_url and not is_ssh_url(repo_url):
                print("❌ Error: La URL debe ser SSH (git@... o ssh://...)")
            repo_url = input("🔗 Ingresa la URL SSH del repositorio: ").strip()

        branch = sys.argv[3] if len(sys.argv) > 3 else ""
        while not branch:
            branch_options = [
                (1, "release", "release"),
                (2, "staging", "staging"),
                (3, "otra", "otra"),
            ]
            branch_choice = interactive_menu(
                "🌿 Selecciona la rama del repositorio", branch_options
            )

            if branch_choice == "otra":
                while not branch:
                    branch = input("🌿 Ingresa el nombre de la rama: ").strip()
            else:
                branch = branch_choice

        odoo_version = sys.argv[4] if len(sys.argv) > 4 else ""
        while not odoo_version:
            version_options = [
                (1, "16.0", "16.0"),
                (2, "17.0", "17.0"),
                (3, "18.0", "18.0"),
                (4, "19.0", "19.0"),
            ]
            odoo_version = interactive_menu(
                "⚙️  Selecciona la versión de Odoo", version_options
            )

        create_instance(name, repo_url, branch, odoo_version)
    except (KeyboardInterrupt, EOFError):
        print("\nOperación cancelada.")
        sys.exit(130)
