FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Create non-root user for secure VPS container execution
RUN groupadd -r catcher && useradd -r -g catcher -m -d /home/catcher catcher

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY oci_catcher ./oci_catcher
COPY main.py .

RUN mkdir -p /app/state /app/logs && chown -R catcher:catcher /app

USER catcher

ENTRYPOINT ["python", "main.py"]
CMD ["run"]
