# The REST API. The image holds code only: data is mounted at /data, or downloaded from the lake
# at start when DEALLENS_LAKE_URL is set.
FROM python:3.11-slim

RUN useradd --create-home --uid 10001 app && install -d -o app /data
WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir ".[serve,azure]"

USER app
# DuckDB keeps extensions in the user's home. Installed now, so nothing is downloaded at run time.
RUN python -c "import duckdb; duckdb.execute('INSTALL fts')"

ENV DEALLENS_DATA_DIR=/data PYTHONUNBUFFERED=1
EXPOSE 8000
CMD ["deallens-api", "--host", "0.0.0.0", "--port", "8000"]
