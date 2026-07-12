FROM apache/superset:latest
USER root
# Plain `pip install` lands in the system Python's site-packages
# (/usr/local/lib/python3.10/site-packages), but Superset actually runs from
# a separate venv at /app/.venv — so the driver installs successfully yet
# stays invisible to the app. --target points pip at the venv's real
# site-packages directory instead (confirmed via /app/.venv/bin/python's
# sys.path).
RUN pip install --no-cache-dir --target=/app/.venv/lib/python3.10/site-packages psycopg2-binary
USER superset
