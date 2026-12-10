FROM nginx:1.28-alpine AS proxy
COPY nginx.main.conf /etc/nginx/nginx.conf
COPY nginx.marico.conf /etc/nginx/templates/default.conf.template
ENV NGINX_ENTRYPOINT_LOCAL_RESOLVERS=1

FROM python:3.12-slim AS app
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements.txt requirements-scale.txt ./
RUN pip install --no-cache-dir -r requirements-scale.txt
COPY marico/ ./marico/
COPY Marico_Synthetic_Data.xlsx ./
USER 10001:10001
CMD ["python", "-m", "marico.server", "--host", "0.0.0.0"]
