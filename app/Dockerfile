FROM python:3.12-slim

WORKDIR /app

# install dependencies in a separate layer so they're cached on code-only changes
COPY requirements.txt .
# setuptools must be installed first — pkg_resources (part of setuptools) is imported
# at module load time by opentelemetry-instrumentation on Python 3.12-slim where
# setuptools is not pre-installed.
RUN pip install --no-cache-dir "setuptools>=70.0.0" && \
    pip install --no-cache-dir -r requirements.txt

COPY . .

# default command is the API server; docker-compose overrides this to "python worker.py" for the worker service
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--log-level", "info"]
