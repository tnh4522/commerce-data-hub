FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY pyproject.toml .
COPY commerce_hub/ ./commerce_hub/
COPY sql/ ./sql/
COPY dashboard/ ./dashboard/
COPY scenarios/ ./scenarios/
COPY fixtures/ ./fixtures/
COPY tests/ ./tests/
COPY scripts/benchmark.py ./scripts/

RUN pip install --no-cache-dir --no-deps -e .

CMD ["python", "-m", "commerce_hub", "--help"]
