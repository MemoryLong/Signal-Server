# Signal-Server 默认 WebSocket 入口。
location /v1/websocket/ {
    include /etc/nginx/conf.d/snippets/signal-http-proxy.inc;
    proxy_buffering off;
    proxy_read_timeout 3600s;
    proxy_send_timeout 3600s;
}

# Storage 凭证仍由 Signal-Server 生成；其余 /v1/storage* 转发到 storage-service。
location = /v1/storage/auth {
    include /etc/nginx/conf.d/snippets/signal-http-proxy.inc;
}

location ^~ /v1/storage {
    include /etc/nginx/conf.d/snippets/signal-http-compat-proxy.inc;
    proxy_pass http://signal_storage_service;
    client_max_body_size 1024m;
}

location = /ping {
    include /etc/nginx/conf.d/snippets/signal-http-compat-proxy.inc;
    proxy_pass http://signal_storage_service;
}

location ^~ /v2/groups {
    include /etc/nginx/conf.d/snippets/signal-http-compat-proxy.inc;
    proxy_pass http://signal_storage_service;
    client_max_body_size 64m;
}

location ^~ /v1/groups {
    include /etc/nginx/conf.d/snippets/signal-http-compat-proxy.inc;
    proxy_pass http://signal_storage_service;
    client_max_body_size 64m;
}

# 本地非 enclave SVR2：原始 protobuf WebSocket，跳过 Noise / attestation。
location ^~ /v1/local-svr2/ {
    include /etc/nginx/conf.d/snippets/signal-http-compat-proxy.inc;
    proxy_pass http://signal_local_svr2;
    proxy_buffering off;
    proxy_request_buffering off;
    proxy_read_timeout 3600s;
    proxy_send_timeout 3600s;
}

location ^~ /v1/local-directory/ {
    include /etc/nginx/conf.d/snippets/signal-http-compat-proxy.inc;
    proxy_pass http://signal_local_directory;
}

# Signal 客户端把 CDN3 上传地址拼到 /signal-cdn 下，再转到 tus 服务。
location ^~ /signal-cdn/tus/ {
    include /etc/nginx/conf.d/snippets/signal-http-compat-proxy.inc;
    rewrite ^/signal-cdn/tus/(.*)$ /tus/$1 break;
    proxy_pass http://signal_tus;
    client_max_body_size 1024m;
    proxy_request_buffering off;
    proxy_buffering off;
}

location ^~ /tus/ {
    include /etc/nginx/conf.d/snippets/signal-http-compat-proxy.inc;
    proxy_pass http://signal_tus;
    client_max_body_size 1024m;
    proxy_request_buffering off;
    proxy_buffering off;
}

# TUS 把附件对象存为 signal-cdn 桶下的 <key>；客户端按 /signal-cdn/attachments/<key> 下载。
location ^~ /signal-cdn/attachments/ {
    include /etc/nginx/conf.d/snippets/signal-http-silo-proxy.inc;
    rewrite ^/signal-cdn/attachments/(.*)$ /signal-cdn/$1 break;
    proxy_pass http://signal_silo;
    client_max_body_size 1024m;
    proxy_request_buffering off;
}

# CDN0（头像 / Sticker）与旧 CDN 路径直接落到 Silo 的 signal-cdn 桶。
location = /signal-cdn {
    include /etc/nginx/conf.d/snippets/signal-http-silo-proxy.inc;
    proxy_pass http://signal_silo;
    client_max_body_size 1024m;
    proxy_request_buffering off;
}

location ^~ /signal-cdn/ {
    include /etc/nginx/conf.d/snippets/signal-http-silo-proxy.inc;
    proxy_pass http://signal_silo;
    client_max_body_size 1024m;
    proxy_request_buffering off;
}

location / {
    include /etc/nginx/conf.d/snippets/signal-http-proxy.inc;
}
