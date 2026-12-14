#!/bin/bash -e

echo "Installing deadspool"

groupadd --system --gid 950 docker-machines
useradd --system --create-home --gid docker-machines --uid 950 deadspool

mkdir -p /opt/deadspool/{bin,conf,data}
cp /build/deadspool-* /opt/deadspool/bin/deadspool

# the default listens on every interface of the container and keeps the messages in /opt/deadspool/data;
# a mounted conf/config.json replaces it, and must then set both addresses itself
cat <<'EOF' > /opt/deadspool/conf/config.json
{
    "smtp": { "address": "0.0.0.0:1025" },
    "http": { "address": "0.0.0.0:8025" },
    "storage": { "data_dir": "/opt/deadspool/data" }
}
EOF

chown -R deadspool:docker-machines /opt/deadspool
chmod 750 /opt/deadspool/bin/deadspool
chmod 640 /opt/deadspool/conf/config.json
chmod 700 /opt/deadspool/data

cat <<'EOF' > /deadspool
#!/bin/bash -e
exec setpriv --reuid=deadspool --regid=docker-machines --init-groups --no-new-privs -- /opt/deadspool/bin/deadspool \
    --config /opt/deadspool/conf/config.json "$@"
EOF

chmod 750 /deadspool
