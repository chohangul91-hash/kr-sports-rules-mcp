FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MCP_TRANSPORT=streamable-http \
    MCP_HOST=0.0.0.0 \
    MCP_PORT=8000 \
    MCP_STATELESS_HTTP=true \
    MCP_RATE_LIMIT_RPM=60

WORKDIR /app

COPY requirements-server.txt ./
RUN pip install --no-cache-dir -r requirements-server.txt

COPY src/__init__.py src/rules_service.py src/mcp_server.py ./src/
COPY db/sports_rules.db.gz ./db/sports_rules.db.gz
RUN python -c "import gzip, shutil; shutil.copyfileobj(gzip.open('db/sports_rules.db.gz','rb'), open('db/sports_rules.db','wb'))" \
    && rm -f db/sports_rules.db.gz

EXPOSE 8000

CMD ["python", "-m", "src.mcp_server"]
