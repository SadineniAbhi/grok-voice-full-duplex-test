FROM nginx:alpine

RUN apk add --no-cache gettext

COPY . /usr/share/nginx/html
COPY nginx.conf.template /etc/nginx/templates-src/nginx.conf.template
COPY docker-entrypoint.sh /docker-entrypoint-custom.sh
RUN chmod +x /docker-entrypoint-custom.sh && \
    rm -f /usr/share/nginx/html/Dockerfile /usr/share/nginx/html/docker-entrypoint.sh \
          /usr/share/nginx/html/nginx.conf.template /usr/share/nginx/html/railway.json

ENV BACKEND_URL=http://localhost:8000
ENV PORT=80
EXPOSE 80

ENTRYPOINT ["/docker-entrypoint-custom.sh"]
