# Signal-Server 独立部署栈

本目录是官方 `signalapp/Signal-Server` 的独立本地部署，不并入业务项目的 `compose.yaml`，
也不连接官方 Signal 网络。业务项目通过 Gateway 适配层或本机回环端口使用它。

源码来自官方仓库 `https://github.com/signalapp/Signal-Server`（本地代码管理仓库
`https://github.com/MemoryLong/Signal-Server`），固定在 `deploy/Dockerfile` 的
`SIGNAL_SERVER_COMMIT`。镜像在 Docker 内用官方 Maven Wrapper 构建，不替换为第三方 fork
或预编译二进制；FoundationDB 客户端库由上游 Maven profile 从官方 release 下载并校验 SHA-256。

## 启动

```bash
cd /d/Signal-Server/deploy
cp .env.example .env    # 填入 S3_ACCESS_KEY / S3_SECRET_KEY / TLS_KEYSTORE_PASSWORD，不要提交 .env
docker compose up -d --build
docker compose ps
docker compose logs -f signal-server
```

`signal-server` 启动时把 `secrets-bundle.template.yml` 渲染到容器内
`/run/signal/secrets-bundle.yml`（0600）；真实凭据只放在本目录 `.env`，
`TLS_KEYSTORE_PASSWORD` 须与 `tls/signal-local.p12` 口令一致。

## 服务

| 服务 | 镜像 | 用途 |
| --- | --- | --- |
| `signal-server` | 本目录 `Dockerfile` 构建 | 官方 Signal-Server，HTTP `8080`、gRPC `50051` |
| `foundationdb` + `foundationdb-init` | `foundationdb/foundationdb:7.3.76` | 单节点消息存储 |
| `dynamodb-local` + `dynamodb-init` | `amazon/dynamodb-local:3.3.2` | 账户、密钥、资料等表；`-inMemory` 运行，重启后重建 32 张表 |
| `silo` + `silo-init` | `pgsty/silo:RELEASE.2026-12-16T00-00-00Z` | 本地 S3 兼容对象存储，初始化 `signal-cdn`、`signal-prekeys`、`signal-asn` 桶，并放开 `signal-cdn` 匿名下载；固定 IP `172.28.0.13:9000` |
| `redis` + `redis-init` | `redis:8.12.2-alpine` | 单节点 Redis Cluster |
| `local-svr2` | 本目录 `local-svr2/Dockerfile` 构建 | 本地非 enclave SVR2（原始 protobuf WebSocket），固定 IP `172.28.0.9:8091` |
| `local-directory` | 本目录 `local-directory/Dockerfile` 构建 | 联系人发现查询（读 DynamoDB `numbers`/`accounts`），固定 IP `172.28.0.10:8090` |
| `cbtemulator` + `storage-service` | `google/cloud-sdk:emulators` + 本目录 `storage/Dockerfile` 构建 | 本地 Bigtable emulator 与官方 Storage 服务（`/v1/storage`、`/v2/groups`、`/v1/groups`、`/ping`），固定 IP `172.28.0.11:10080` |
| `tusd` | 本目录 `tus/Dockerfile` 构建 | 本地 TUS 附件上传（Signal JWT 鉴权，完成后写入 Silo `signal-cdn`），固定 IP `172.28.0.12:1080` |

`nginx/` 保存 `signal.memorylong.com` 的入口模板；upstream 通过 Docker DNS
`127.0.0.11` 按服务名动态解析，单个服务不可用只影响对应路由（502），不会导致 nginx
启动失败。需显式同步到宿主机 nginx 的 `conf.d`
（`signal.conf`、`snippets/signal-http-proxy.inc`、`snippets/signal-http-locations.inc`、
`snippets/signal-http-compat-proxy.inc`、`snippets/signal-http-silo-proxy.inc`）并执行
`nginx -t && nginx -s reload`，当前运行中的 nginx 尚未同步。
TLS 片段 `snippets/signal-memorylong-tls.inc` 仍仅由宿主机维护。路由规则见
`DESIGN-selfhost-deployment.md` 2.1、3.3.4。

Redis 单节点 Cluster 与 ASN 空 gzip 的约束见 `DESIGN-selfhost-deployment.md` 2.2；
TLS/PKCS12 与客户端根证书契约见同文 2.3；宿主仅发布回环端口 HTTP
`127.0.0.1:18080` 与 gRPC `127.0.0.1:15051`，容器网络与地址分配见同文 2.1；
Phase 6 本地非 enclave 兼容服务（SVR2/目录/Storage/tus）见同文 3.3。

首次构建会下载上游依赖，其中 `org.signal:libsignal-server:0.109.1` 约 272 MB。
若 `deploy/m2` 存在，Dockerfile 会优先将其作为本地 Maven 仓库种子，避免重复下载；
`deploy/m2` 已被 git 忽略，不入库；上游模块编译缓存位于 BuildKit `/root/.m2` cache mount。

## 本地试跑边界

- `registrationService`、`paymentsService.externalClients`、`braintree.pubSubPublisher`、
  `callQualitySurvey.pubSubPublisher` 使用上游 test-jar 的 stub，`dynamicConfig` 为静态配置；
  仅适合本地联调，不代表可接入真实短信、支付或推送。
- `secrets-bundle.template.yml` 来自上游测试密钥包，仅用于本地试跑，不可用于生产。
- 验证现状与全功能目标见 `DESIGN-selfhost-deployment.md` 3.1、3.3、5.2；兼容服务设计放弃
  SGX/DCAP、Intel 认证与远程证明，禁止用于生产。
- 持久卷为 `signal-server_*` named volume（其中 `local-svr2-data`、`tusd-data` 由兼容服务使用）；
  不要执行 `docker compose down -v`。`dynamodb-local` 与 `cbtemulator` 为内存态，
  重启后分别由 `dynamodb-init`、`storage-service` 启动时的 `BigtableInit` 重建表结构；
  FoundationDB、Silo、Redis、`local-svr2`、`tusd` 使用各自 named volume，`local-directory` 与 `storage-service` 无状态。
