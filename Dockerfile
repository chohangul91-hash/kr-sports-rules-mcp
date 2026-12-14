FROM python:3.12-slim

ARG SPORTS_RULES_DB_URL="https://github.com/chohangul91-hash/kr-sports-rules-mcp/releases/download/db-latest/sports_rules.db.gz"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MCP_TRANSPORT=streamable-http \
    MCP_HOST=0.0.0.0 \
    MCP_ALLOWED_HOSTS=127.0.0.1:*,localhost:* \
    MCP_TRUST_PROXY=false \
    MCP_TRUSTED_PROXY_HOPS=1 \
    MCP_STATELESS_HTTP=true \
    MCP_RATE_LIMIT_RPM=60 \
    SPORTS_RULES_MIN_REGS=1000 \
    SPORTS_RULES_DB_URL=${SPORTS_RULES_DB_URL}

WORKDIR /app

COPY requirements-server.txt ./
RUN pip install --no-cache-dir -r requirements-server.txt

COPY src/__init__.py src/rules_service.py src/mcp_server.py ./src/
# .sha256 변경 시 Docker 빌드 캐시를 자동 무효화해 재배포 때 최신 DB 반영
ADD ${SPORTS_RULES_DB_URL}.sha256 /tmp/sports_rules.db.gz.sha256
RUN python -m src.mcp_server --download-db --force && rm -f /tmp/sports_rules.db.gz.sha256

EXPOSE 8000

CMD ["python", "-m", "src.mcp_server"]
