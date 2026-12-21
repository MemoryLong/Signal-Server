# Silo（S3 兼容）使用 path-style；固定 Host 避免 MINIO_DOMAIN 虚拟主机解析。
proxy_http_version 1.1;

proxy_set_header Host silo:9000;
proxy_set_header X-Real-IP $remote_addr;
proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
proxy_set_header X-Forwarded-Proto https;
proxy_set_header X-Forwarded-Host $host;
