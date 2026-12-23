# NetPlanEnv as an AgentEnv environment (`netplan-occ`) on streamable HTTP MCP port 18765.
# Build context: envs/netplan
#   docker build -f agentenv/Dockerfile -t netplan-occ-agentenv .
FROM python:3.12-slim
LABEL org.opencontainers.image.source="https://github.com/adithya-s-k/FineEnvs" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.description="NetPlanEnv (netplan-occ): US–Canada–Europe regular-operations network planning environment for AgentEnv."
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN pip install "agentenv-framework-protocol==0.1.338" "fastmcp==3.4.8" "mcp==1.30.0" "pydantic==2.13.5" "httpx==0.28.1"
WORKDIR /app
COPY core /app/core
COPY agentenv/pyproject.toml /app/agentenv/pyproject.toml
COPY agentenv/netplan_agentenv /app/agentenv/netplan_agentenv
RUN pip install --no-deps /app/core /app/agentenv && useradd --create-home --uid 1000 netplan
USER netplan
EXPOSE 18765
CMD ["python", "-m", "netplan_agentenv.server"]
