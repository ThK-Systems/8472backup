FROM nginx:stable-alpine

COPY builder/nginx.conf /etc/nginx/conf.d/default.conf
COPY content/ /usr/share/nginx/html/

EXPOSE 80
