# Build a partir da raiz do repositório:
#   docker build -f clinicas/Dockerfile -t clinicas .
FROM python:3.12-slim
WORKDIR /srv
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY clinicas/requirements.txt /srv/clinicas/requirements.txt
RUN pip install --no-cache-dir -r /srv/clinicas/requirements.txt
COPY clinicas /srv/clinicas
RUN useradd --create-home app
USER app
EXPOSE 8010
CMD ["uvicorn", "clinicas.main:app", "--host", "0.0.0.0", "--port", "8010", "--proxy-headers"]
