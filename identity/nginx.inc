# Include inside the HTTPS-only server for eda.ibiskander.ru.
# The separate access and owner endpoints must not be sent to identity.
location ~ ^/(?:auth(?:/[A-Za-z0-9_-]+)?|login(?:/google|/yandex)?|token|jwks|session/end(?:/confirm)?|\.well-known/(?:oauth-authorization-server|openid-configuration))$ {
    access_log off;
    error_log stderr crit;
    client_max_body_size 16k;
    proxy_set_header Host eda.ibiskander.ru;
    proxy_set_header X-Forwarded-Host eda.ibiskander.ru;
    proxy_set_header X-Forwarded-Proto https;
    proxy_set_header X-Eda-Client-IP $remote_addr;
    proxy_set_header X-Forwarded-For "";
    proxy_set_header Forwarded "";
    proxy_set_header Authorization "";
    proxy_pass http://127.0.0.1:8006;
}
