ARG POSTGRES_IMG_VERSION=16
FROM postgres:${POSTGRES_IMG_VERSION}
ARG POSTGRES_IMG_VERSION

USER root
RUN apt-get update && apt-get install -y postgresql-${POSTGRES_IMG_VERSION}-pgvector && rm -rf /var/lib/apt/lists/*
# pgvector no viene marcado como trusted: solo un superusuario puede crearlo, y
# los roles app_* de cada instancia son NOSUPERUSER a propósito. Odoo 19 (módulo
# ai) hace su propio 'CREATE EXTENSION vector' al instalarse, así que en toda
# base nueva fallaba con 'type "vector" does not exist'. Como trusted, el dueño
# de la base (el rol de la instancia) puede crearla sin superusuario.
RUN control=/usr/share/postgresql/${POSTGRES_IMG_VERSION}/extension/vector.control \
    && test -f "$control" \
    && { grep -q '^trusted' "$control" || echo 'trusted = true' >> "$control"; }
COPY .resources/db_install_extensions.sh /docker-entrypoint-initdb.d/install_extensions.sh
COPY .resources/db_create_app_role.sh /docker-entrypoint-initdb.d/zz_create_app_role.sh
RUN chmod +x /docker-entrypoint-initdb.d/install_extensions.sh /docker-entrypoint-initdb.d/zz_create_app_role.sh