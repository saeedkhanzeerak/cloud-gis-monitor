# PostGIS plus the backup scripts. The database and the backup service both use this image, so
# pg_dump always has the same version as the server, and WAL files have one owner.
FROM postgis/postgis:18-3.7
COPY --chmod=755 scripts/ /usr/local/lib/gismon/
COPY --chmod=755 docker/initdb/10-gismon.sh /docker-entrypoint-initdb.d/20-gismon.sh
# Created here, because a new named volume takes its owner from the image.
RUN install -d -o postgres -g postgres -m 755 /backups /pitr
ENV PATH=/usr/local/lib/gismon:$PATH
# The official entrypoint works without root when the data directory belongs to this user.
USER postgres
