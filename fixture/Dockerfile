FROM lot11006-pg17-systemd
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends python3-psycopg && apt-get clean && rm -rf /var/lib/apt/lists/*
