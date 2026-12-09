#!/bin/bash -e

echo "Installing tempo"

groupadd --system --gid 950 docker-machines
useradd --system --create-home --gid docker-machines --uid 950 tempo

mkdir -p /opt/tempo/{bin,conf,data,wal,blocks}

cp /build/tempo-*/tempo* /opt/tempo/bin/

cat <<'EOF' >> /opt/tempo/conf/tempo.yml
server:
  http_listen_port: 3200
distributor:
  receivers:
    otlp:
      # without an endpoint the receivers listen on localhost only, unreachable from outside the container
      protocols:
        http:
          endpoint: 0.0.0.0:4318
        grpc:
          endpoint: 0.0.0.0:4317
storage:
  trace:
    backend: local
    wal:
      path: /opt/tempo/wal
    local:
      path: /opt/tempo/blocks
# these modules default to /var/tempo, which the tempo user cannot create
live_store:
  shutdown_marker_dir: /opt/tempo/data/live-store/shutdown-marker
  wal:
    path: /opt/tempo/data/live-store/wal
block_builder:
  wal:
    path: /opt/tempo/data/block-builder/wal
backend_scheduler:
  local_work_path: /opt/tempo/data/backend-scheduler
EOF


cat <<'EOF' > /tempo
#!/bin/bash -e
exec setpriv --reuid=tempo --regid=docker-machines --init-groups --no-new-privs -- /opt/tempo/bin/tempo -config.file /opt/tempo/conf/tempo.yml "$@"
EOF

chown -R tempo:docker-machines /opt/tempo
find /opt/tempo -type f -exec chmod 600 {} \;
find /opt/tempo -type d -exec chmod 700 {} \;
chmod 700 /opt/tempo/bin/tempo
chmod 700 /tempo


