FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 MPLCONFIGDIR=/tmp
WORKDIR /srv
COPY analyst_sandbox/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY analyst_sandbox/app.py analyst_sandbox/runner.py ./
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin sandbox
USER 10001
EXPOSE 8100
CMD ["python", "-m", "uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8100"]
