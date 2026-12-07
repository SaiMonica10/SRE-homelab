FROM python:3.12-slim

WORKDIR /app

# install dependencies in a separate layer so they're cached on code-only changes
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# default command is the API server; docker-compose overrides this to "python worker.py" for the worker service
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--log-level", "info"]
