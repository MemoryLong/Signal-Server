# Signal-Server 默认入口的公共转发指令。
include /etc/nginx/conf.d/snippets/signal-http-compat-proxy.inc;
proxy_pass http://signal_http;
