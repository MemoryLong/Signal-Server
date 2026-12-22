# Signal-Server 自部署与运维设计

- 文档版本：v1.3
- 更新日期：2026-12-20
- 设计边界：本地部署栈定制（compose、端口、固定容器 IP）、TLS/PKCS12 与自签 CA、secrets 与本地配置、本地缺口与非 enclave 兼容服务（SVR2/CDSI/Storage/Sticker）、实施计划、协议验收与运维。
- 配套文档：宿主机网络见 `DESIGN-network.md`；服务端协议架构见 `DESIGN-signal-architecture.md`；客户端见 `D:\Signal-Android\tools\local-signal-test\README.md`。

**不要用于生产构建，也不要提交任何二进制文件、证书、私钥或 `.env`。**

## 1. 目标与范围

| 编号 | 目标 | 优先级 |
| --- | --- | --- |
| G1 | 公网可达，客户端完成注册、PIN、联系人发现、Storage/Sticker 与聊天 | P0 |
| G2 | 协议完整，不降级（gRPC + h2 Extended CONNECT） | P0 |
| G3 | 零成本 | P0 |
| G4 | 重启后自动恢复 | P1 |

功能路线：自部署按功能落全设计，本地实现 SVR2、目录查询、Storage/Sticker 等兼容服务；**明确放弃 SGX/DCAP 硬件、Intel PCS/PCCS、远程证明、`MRENCLAVE` 校验与 Noise attestation**，以受信本地服务替代 enclave 隔离。该路线仅用于本地自建联调，**禁止用于生产**。

本设计只覆盖 `deploy/` 下的部署栈与运维。非目标：IPv4-only 兼容、高可用/多活、SVRB/云备份恢复、生产级 enclave 安全、客户端补丁实现、宿主机 IPv6/DNS/portproxy/防火墙配置；本地兼容服务设计见 3.3。

## 2. 部署栈与个性化配置

部署视图（公网入口见 `DESIGN-network.md`，服务端协议见 `DESIGN-signal-architecture.md`）：

```mermaid
flowchart TB
  subgraph Inputs["项目 deploy 目录与宿主机配置"]
    CFG["config/signal-server.yml<br/>grpc.* / tlsKeyStore.path"]
    ENV[".env（不入库）<br/>S3_ACCESS_KEY / S3_SECRET_KEY / TLS_KEYSTORE_PASSWORD"]
    TPL["secrets-bundle.template.yml"]
    P12["tls/signal-local.p12<br/>signal-local + signal-memorylong"]
    ROOT["tls/memorylong-root-ca.der<br/>客户端根槽位补丁导出"]
  end

  subgraph DD["Docker Desktop（Windows 宿主机）"]
    Ingress["nginx 容器：signal.memorylong.com 入口分流<br/>resolver 127.0.0.11 · REST/WS · 兼容服务 · CDN · tus"]
    CDNS["Docker 内置 DNS 127.0.0.11<br/>容器 loopback，仅容器内部可达<br/>非 service_net IPAM 地址"]

    subgraph ServiceNet["service_net 172.28.0.0/16（external）"]
      SS["signal-server（service_net 动态 IP）<br/>挂载 /etc/signal/tls.p12:ro<br/>127.0.0.1:18080 → 8080<br/>127.0.0.1:15051 → 50051"]
      SVR["local-svr2 172.28.0.9 :8091<br/>SVR2 原始 protobuf WebSocket"]
      DIR["local-directory 172.28.0.10 :8090<br/>联系人发现 HTTP API"]
      STO["storage-service 172.28.0.11 :10080<br/>Storage / Groups 接口"]
      TUS["tusd 172.28.0.12 :1080<br/>tus 可恢复上传"]
      SILO_NET["Silo 172.28.0.13 :9000<br/>nginx path-style 入口"]
    end

    subgraph Deps["signal-server-internal 172.30.0.0/24"]
      FDB["FoundationDB :4500"]
      DDB["DynamoDB Local :8000<br/>-inMemory"]
      RDS["Redis :6379"]
      SILO["Silo S3 :9000/9001<br/>signal-cdn 等桶"]
      BT["cbtemulator :8086<br/>storage 元数据（内存态）"]
      SVRDB[("local-svr2-data<br/>SQLite 卷")]
      TUSDB[("tusd-data<br/>上传暂存卷")]
    end
  end

  Client["Signal-Android 客户端补丁<br/>见客户端设计文档"]

  CFG --> SS
  ENV -->|容器环境变量| SS
  TPL -->|docker-entrypoint.sh 渲染<br/>/run/signal/secrets-bundle.yml（0600）| SS
  P12 -->|只读挂载| SS
  ROOT -.-> Client
  Client -->|HTTPS 公网| Ingress
  Ingress -.->|服务名动态解析| CDNS
  CDNS -.->|动态解析| SS
  CDNS -.->|动态解析| SVR
  CDNS -.->|动态解析| DIR
  CDNS -.->|动态解析| STO
  CDNS -.->|动态解析| TUS
  CDNS -.->|动态解析| SILO_NET
  Ingress --> SS
  Ingress --> SVR
  Ingress --> DIR
  Ingress --> STO
  Ingress --> TUS
  Ingress -->|/signal-cdn 与 /signal-cdn/attachments| SILO_NET
  SILO_NET --- SILO
  SS --> FDB
  SS --> DDB
  SS --> RDS
  SS --> SILO
  SVR --> SVRDB
  DIR --> DDB
  STO --> BT
  STO --> SILO
  TUS --> TUSDB
  TUS --> SILO
```

> 公共 gRPC 入口仍按 `DESIGN-network.md` 直连 signal-server `50051`；本图只表达 `signal.memorylong.com` 上的伴生服务分流。兼容服务为非 enclave 本地实现，仅用于本地自建联调，禁止用于生产。

### 2.1 compose 与端口

`deploy/compose.yaml` 中 `signal-server` 的端口、挂载与网络：

```yaml
services:
  signal-server:
    volumes:
      - ./tls/signal-local.p12:/etc/signal/tls.p12:ro
    ports:
      - "127.0.0.1:18080:8080"
      - "127.0.0.1:15051:50051"
    networks:
      signal-deps: {}
      # 固定 IP 172.28.0.7 在共享 service_net 上可能被动态容器抢占，改为动态分配。
      service-net: {}

networks:
  signal-deps:
    name: signal-server-internal
    ipam:
      config:
        - subnet: 172.30.0.0/24
  service-net:
    name: service_net
    external: true
```

前置检查：`service_net` 已有 IPv4 子网。

```bash
docker network inspect service_net --format '{{json .IPAM.Config}}'
# 期望包含 {"Subnet":"172.28.0.0/16", ...}
```

`signal-server` 在共享 `service_net` 上不固定 IP，由 Docker 内置 DNS 按服务名解析；nginx 上游通过 `resolver 127.0.0.11` 与 `resolve` 按服务名动态解析，单个服务缺失或 IP 冲突时仅该路由返回 502，不再阻止 nginx 启动或缓存旧地址。兼容服务固定 IP 冲突时仍应停止冲突容器或调整地址；禁止改用 `0.0.0.0:50051`。`portproxy` 到 `127.0.0.1:15051` 的原因见 `DESIGN-network.md` 2.1、4.1。

本地兼容服务只加入 `service-net` / `signal-deps`，**不发布到宿主机端口**，由 `signal.memorylong.com` 入口按路径转发；compose 中仍保留 `.9`–`.13` 固定 IP，但 nginx 模板已改为按服务名动态解析，不再依赖这些地址：

| 服务 | 固定 IP | 容器端口 | 入口路径 | 职责 |
| --- | --- | --- | --- | --- |
| `local-svr2` | `172.28.0.9` | `8091` | `/v1/local-svr2/` | 非 enclave SVR2 PIN 备份/恢复 WebSocket |
| `local-directory` | `172.28.0.10` | `8090` | `/v1/local-directory/` | 联系人发现查询（读 DynamoDB） |
| `storage-service` | `172.28.0.11` | `10080` | `/v1/storage*`（除 `/auth`）、`/ping`、`/v2/groups*`、`/v1/groups*` | 官方 storage-service，本地 Bigtable emulator 后端 |
| `tusd` | `172.28.0.12` | `1080` | `/tus/`、`/signal-cdn/tus/` | TUS 可恢复上传（Signal JWT 鉴权），完成后落 Silo `signal-cdn` |
| `silo` | `172.28.0.13` | `9000` | `/signal-cdn`、`/signal-cdn/*`，其中 `/signal-cdn/attachments/*` 改写为桶内 `<key>` | S3 兼容对象存储；`signal-cdn` 桶允许匿名下载 |

入口路径约束（模板见 `deploy/nginx/`；运行中的宿主机 nginx 需显式同步模板并执行 `nginx -t && nginx -s reload`，当前尚未同步）：

- `/v1/storage/auth`、`/v2/svr/auth`、`/v2/directory/auth` 与默认 `/` 路由由 signal-server `8080` 处理。
- `/v1/storage/manifest*`、`/v1/storage/read`、`PUT/DELETE /v1/storage`、`/ping`、`/v2/groups*`、`/v1/groups*` 转发到 `storage-service`。
- `/signal-cdn/tus/*` 在 nginx 内改写为 `/tus/*` 后转发 `tusd`（客户端把服务端返回的 TUS `Location` 拼到 `/signal-cdn` 基路径下）。
- `/signal-cdn/attachments/<key>` 改写为 `/signal-cdn/<key>` 后转发 Silo（TUS 完成对象直接以 `<key>` 为桶内对象名）；其余 `/signal-cdn/*`（CDN0 头像/Sticker）直接转发 Silo，并固定 `Host: silo:9000` 使用 path-style。

### 2.2 本地配置与个性化

- **版本与构建**：源码固定为 `signalapp/Signal-Server` commit `6bfe101c7d9548995cde436e4c689a349d477f7b`；由 `Dockerfile` 在 Docker 内用官方 Maven Wrapper 构建，不使用第三方 fork 或预编译二进制。依赖服务与试跑边界见 `deploy/README.md`。
- **gRPC 配置**：保留上游端口承载配置 `grpc.bindAddress: 0.0.0.0`、`grpc.port: 50051`、`grpc.websocketPort: 8080`、`grpc.h2c: false`；`8080` 的 `server.applicationConnectors` 使用 h2c；TLS 配置见 2.3。
- **secrets 渲染**：容器启动时 `docker-entrypoint.sh` 将容器环境变量中的 `${S3_ACCESS_KEY}`、`${S3_SECRET_KEY}`、`${TLS_KEYSTORE_PASSWORD}` 渲染到 `/run/signal/secrets-bundle.yml`（0600）；compose 从本机 `.env` 取值，`.env` 不入库。
- **本地试跑边界**：`secrets-bundle.template.yml` 使用上游测试密钥包；`registrationService`、`paymentsService.externalClients`、`braintrust.pubSubPublisher`、`callQualitySurvey.pubSubPublisher` 使用上游 test-jar stub，`dynamicConfig` 使用静态配置；`grpcAllowList.enableAll: true` 放行全部 gRPC 方法（认证仍由服务端拦截器约束）。仅限本地联调，上线前按 C10 替换正式 secrets 并收窄 allowlist。
- **本地兼容服务配置**：`attachments.maxAttachmentUploadSizeInBytes: 104857600`（100 MiB）、`maxMessageBackupUploadSizeInBytes: 1073741824`（1 GiB）；`cdn.baseUrl: https://signal.memorylong.com/signal-cdn`（Signal-Server 自身 S3 客户端仍用 `endpointOverride: http://silo:9000`）；`tus.uploadUri: https://signal.memorylong.com/tus`（无尾斜杠，`TusAttachmentGenerator` 追加 `/attachments`）；`storageService.uri: http://storage-service:10080`、`svr2.uri: http://local-svr2:8091`（供账号删除时调用内网 `DELETE /v1/storage`、`DELETE /v1/delete`）；`dynamicConfig.object.experiments.cdn3.enrollmentPercentage: 100` 使附件上传走 CDN3/TUS；`directoryV2.client` 与各 `userAuthenticationTokenSharedSecret`/CA 使用现有测试凭证配置。
- **持久化**：使用 `signal-server_*` named volume，禁止 `docker compose down -v`；另增 `local-svr2-data`（SQLite）、`tusd-data`（上传暂存文件，完成后写入 Silo）；`dynamodb-local` 与 `cbtemulator` 为内存态，重启后分别由 `dynamodb-init`、`storage-service` 启动时的 `BigtableInit` 重建表结构；`silo-init` 初始化 `signal-cdn`、`signal-prekeys`、`signal-asn` 桶（ASN 为空 gzip TSV），并对 `signal-cdn` 执行 `mc anonymous set download`。

### 2.3 TLS 证书与 PKCS12

服务端与客户端均为自建联调环境，使用本地自签 CA（`MemoryLong Local Root CA`），不使用 Let's Encrypt、Cloudflare API 或证书续签任务。

- `config/signal-server.yml`：`tlsKeyStore.path: /etc/signal/tls.p12`；`SniMapper` 按 PKCS12 各 key entry 的 DNS SAN 建立 SNI 映射，只提供 TLSv1.3 + ALPN `h2`。
- 口令来自 `secret://tlsKeyStore.password`，由 `secrets-bundle.template.yml` 的 `${TLS_KEYSTORE_PASSWORD}` 渲染，真实值仅在 `.env`。
- `signal-server` 仅挂载 `./tls/signal-local.p12:/etc/signal/tls.p12:ro`，不挂载 PEM。PKCS12 保留两个 key entry：
  - `signal-local`：官方 staging 域名与 localhost 测试证书，保留用于本地回归；
  - `signal-memorylong`：本地 CA 证书。
    - 叶证书：`CN=signal.memorylong.com`，SAN 包含 `grpc.signal.memorylong.com`、`signal.memorylong.com`、`localhost`、`127.0.0.1`、`10.0.2.2`；ECDSA P-256。
    - 证书链：叶证书 + `MemoryLong Local Root CA`（RSA 2048，`CA:TRUE`），chain length 2；叶证书与根证书有效期均至 2046-12-14。
    - 私钥仅保存在本机 `deploy/tls/signal-local.p12`，不入库。
- 客户端信任契约：
  - 原生 libsignal gRPC 由客户端 `patch-libsignal-root.py` 替换内嵌根槽位，嵌入 `MemoryLong Local Root CA`（`deploy/tls/memorylong-root-ca.der`，889 字节 DER，不含私钥）。
  - `signal.memorylong.com` 的 Java/OkHttp REST、本地 SVR2/目录兼容服务与 Storage/CDN 均走现有 Cloudflare/nginx 公网证书，客户端继续信任系统 CA（C24、C25、C26）。
  - 服务端证书 SAN 必须包含 `grpc.signal.memorylong.com`，不接受仅 CN。

验收命令：

```powershell
docker exec signal-server-signal-server-1 keytool -list -v `
  -alias signal-memorylong -keystore /etc/signal/tls.p12 `
  -storepass:env TLS_KEYSTORE_PASSWORD
openssl s_client -connect 127.0.0.1:15051 -servername grpc.signal.memorylong.com -alpn h2 -brief
```

`openssl s_client -brief` 不校验证书链锚点，根锚点以 `keytool -list -v` 的证书链与 Issuer 为准。证书有效至 2046-12-14；轮换时手工更新 `signal-memorylong` 并同步客户端根证书。

## 3. 本地缺口、独立服务与风险

### 3.1 部署缺口

| 编号 | 缺口 / 待验证项 | 依据 | 处置 | 状态 |
| --- | --- | --- | --- | --- |
| C10 | 测试 secrets 与 gRPC allowlist 暴露面 | `grpcAllowList.enableAll: true`；secrets 为上游测试密钥 | 本地接受；上线前替换正式 secrets 并最小化 `enabledServices`/`enabledMethods` | 已审查（生产前整改） |
| C18 | 伴生入口完整流程回归 | 注册、验证码、资料、账号属性、`/v2/config`、`/v2/directory/auth`、`/v1/storage/auth` 正常；原缺口为 SVR2、目录查询、Storage/Sticker 无后端 | 按 3.3 落地本地兼容服务后，执行 PIN、联系人发现、Storage/Sticker 与消息全流程回归 | 兼容服务已就绪；待客户端适配与全流程回归 |
| C24 | 本地非 enclave SVR2 未实现（PIN 创建失败） | 原 `/v1/{mrEnclave}` WebSocket 404，客户端映射 `EnclaveNotFound` | 部署 `local-svr2`，客户端 `Svr2Socket` 以原始 protobuf 直连本地服务，详见 3.3.2 | 后端已实现并验证；待客户端回归 |
| C25 | 联系人发现不可用 | 原生 libsignal CDSI 强制 SGX/DCAP 证明与预期 `MRENCLAVE` | 部署 `local-directory`，客户端查询改走本地 HTTP API，跳过原生证明，详见 3.3.3 | 后端已实现并验证；待客户端回归 |
| C26 | Storage / Sticker CDN 未实现 | `/v1/storage/manifest*`、sticker 资源 404 | 部署官方 `storage-service` + Bigtable emulator + Silo + `tusd`，入口按路径转发，详见 3.3.4 | 后端已实现并验证；待客户端回归 |
| G1 | 端到端消息闭环未完成 | 公网 IPv6 TLS/ALPN、真机注册/资料/gRPC WebSocket 200+keepalive 已通过；双账号/双端消息与关闭 Wi-Fi 的移动数据验收未做 | 完成双账号/双端消息闭环及移动数据完整验收；单机 Note to Self 不经过服务端，不作为验收依据 | 部分验证（待消息闭环） |

网络缺口（C21、C22、C23、C27）见 `DESIGN-network.md` 5.1。

伴生能力实现策略：

- **功能落全**：不再以 Disable PIN、跳过 CDSI 或忽略 Storage/Sticker 404 作为最终方案；按 3.3 实现本地非 enclave 兼容服务，并完成 C18 回归。
- **放弃项（仅本地）**：SGX/DCAP 硬件与驱动、Intel PCS/PCCS、SGX Quote/PCK、远程证明、`MRENCLAVE` 校验、Noise attestation、enclave 内存隔离。
- **保留项**：TLS/自签 CA、`/v2/{svr|directory}/auth`、`/v1/storage/auth`、客户端 PIN 的 KBS/AES-GCM 加密逻辑、Signal 账号与 E2EE 消息协议、本地 DynamoDB/FDB/Redis/Silo 数据。
- **SVRB/云备份**：不在本次兼容范围，验收不包含云备份还原。
- **不提供假 stub**：兼容服务按 3.3 显式实现业务协议；不使用返回固定 404/空数据的占位服务。单机 Note to Self 不经过服务端，不作为服务端投递验收依据。

### 3.2 风险登记

| 编号 | 风险 | 影响 | 概率 | 对策 |
| --- | --- | --- | --- | --- |
| R3 | Docker Desktop 网络不稳定 | 偶发中断 | 中 | 长期迁移原生 Linux |
| R4 | 非 enclave 兼容服务无硬件隔离与远程证明 | PIN 数据、目录查询依赖本地服务与 TLS；服务端或卷被读取即可见状态/元数据 | 高（若暴露公网） | 仅用于本地自建联调，不部署生产、不开放给不可信用户；生产前替换为真实 enclave 或取消该能力 |

网络风险 R1/R2 见 `DESIGN-network.md` 5.3。

### 3.3 本地非 enclave 兼容服务设计（C24/C25/C26）

#### 3.3.1 决策与边界

- 以功能落全为目标，在 `deploy/compose.yaml` 中增加本地兼容服务；**跳过硬件与 Intel 认证**，不要求 SGX/DCAP、Intel PCS/PCCS、Quote/PCK、远程证明、`MRENCLAVE` 或 Noise attestation。
- 只替代服务侧证明与 enclave 隔离，不改变 Signal-Server 的业务 API、客户端 PIN 加密逻辑、账号/消息协议与端到端加密。
- 兼容服务的源码、容器定义、配置与初始化脚本统一放在 `deploy/` 下（如 `deploy/local-svr2/`、`deploy/local-directory/`、`deploy/storage/`）；不提交构建产物、证书、私钥或 `.env`。
- 兼容服务不单独发布宿主机端口，仅经 `signal.memorylong.com` 入口访问；用于自用本地联调并限制访问范围，生产禁止使用。上游 SGX/DCAP 原理见 `DESIGN-signal-architecture.md` 7；客户端改造点见客户端设计文档。

#### 3.3.2 SVR2 / PIN（C24）

| 项 | 设计 |
| --- | --- |
| 组件 | `local-svr2`（`deploy/local-svr2/app.py`，固定 IP `172.28.0.9`，容器端口 `8091`）；SQLite 数据卷 `local-svr2-data` |
| 客户端入口 | 客户端经 `wss://signal.memorylong.com/v1/local-svr2/{mrEnclave}` 连接，Basic 凭证来自 `GET /v2/svr/auth`；具体客户端改造见客户端设计文档 |
| 服务端入口 | 公网路径 `/v1/local-svr2/{mrEnclave}` 由 nginx 转发；Signal-Server 账号删除调用 `DELETE {svr2.uri}/v1/delete`，本地将 `svr2.uri` 指向 `http://local-svr2:8091`；该内部删除路由不对公网暴露。Basic 用户名取自 Signal-Server 派生用户名，本地只校验 Basic 头存在并以用户名隔离记录 |
| 线协议 | WebSocket 二进制帧直接承载 `SVR2.proto` 的 `Request`/`Response`：`backup`、`expose`、`restore`、`delete`。服务端 `onOpen` 不发送握手帧，直接读取客户端 `Request` 帧并返回 `Response` 帧；不进行 Quote 校验、Noise 握手或 `MRENCLAVE` 比对 |
| 存储与状态 | 按 Basic 认证用户名隔离；保存 `accessKey/data/maxTries/triesRemaining`。`backup` 存 pending；`expose` 将 pending 发布为 active 并替换旧值；`restore` 命中返回 `OK` 与数据，不命中递减 `tries` 并返回 `PIN_MISMATCH`，归零删除并返回 `MISSING`；`delete` 清除；语义与 `SVR2.proto` 一致 |
| 客户端数据边界 | PIN 数据仍由客户端加密后上传，服务端只保存密文与尝试计数；客户端加密与恢复流程见客户端设计文档 |
| 验收 | 正常创建 PIN、重启后恢复 PIN、错误 PIN 返回剩余次数、`DELETE /v1/delete` 清理；Disable PIN 仅保留为回退，不作为验收目标 |

#### 3.3.3 联系人发现（C25）

| 项 | 设计 |
| --- | --- |
| 组件 | `local-directory`（`deploy/local-directory/app.py`，固定 IP `172.28.0.10`，容器端口 `8090`），只读访问 `dynamodb-local` 的 `numbers`、`accounts` 表 |
| 客户端入口 | 客户端经 `POST https://signal.memorylong.com/v1/local-directory/lookup` 查询，Basic 凭证来自 `GET /v2/directory/auth`；具体客户端改造见客户端设计文档 |
| 请求/响应 | Basic 认证；请求 JSON `{ "e164s": [...], "serviceIds": {...}, "token": "<base64>" }`（同时接受 `previousE164s`、`newE164s` 并合并去重）；响应 `{ "results": { "<e164>": { "aci": "<uuid>", "pni": "<uuid>" } }, "token": "<base64>" }`；未注册号码不返回条目。`token` 原样回显，缺省时随机生成；`serviceIds` 本地不透明处理 |
| 数据映射 | `numbers` 主键 `P`（E.164，S）得到 `U`（UUID，B），再以 `accounts` 主键 `U` 取得 `PNI`；返回 `aci=U`、`pni=PNI`。DynamoDB `BatchGetItem` 按 100 个 key 分片并重试 `UnprocessedKeys`；无记录视为未注册；DynamoDB `-inMemory` 重启清空后目录随账号库同步清空 |
| 证明与安全 | 本地服务不校验证书证明、Quote、`MRENCLAVE` 或 Intel 链；仅校验 Basic 头存在并记录用户名；联系人刷新与 token 流程由客户端设计文档定义 |
| 验收 | 已注册号码可被另一账号按手机号发现并建立会话；未注册号码无结果；服务端日志无 SGX/DCAP/Intel 请求 |

#### 3.3.4 Storage / Sticker CDN（C26）

| 项 | 设计 |
| --- | --- |
| 组件 | 官方 `signalapp/storage-service`（`deploy/storage/Dockerfile` 固定 commit `0073461a59b9db536ff8f9ff8e79e3bd866acef7`，固定 IP `172.28.0.11`，端口 `10080`）；本地 `cbtemulator`（`google/cloud-sdk:emulators`，端口 `8086`，内存态无卷）；现有 Silo `signal-cdn` 桶（固定 IP `172.28.0.13`）；`tusd`（`deploy/tus/app.py`，固定 IP `172.28.0.12`，端口 `1080`，卷 `tusd-data`） |
| 客户端入口 | 保持官方 Storage API：`GET /v1/storage/manifest`、`GET /v1/storage/manifest/version/{version}`、`PUT /v1/storage/read`、`PUT /v1/storage?sendRemoteManifestOnConflict=false`、`DELETE /v1/storage`、`GET /ping`，以及 Groups API `/v2/groups*`、`/v1/groups*`；凭证仍来自 signal-server `/v1/storage/auth` |
| 入口路由 | nginx 精确匹配 `/v1/storage/auth` → signal-server `8080`；其余 `/v1/storage*`、`/ping`、`/v2/groups*`、`/v1/groups*` → `storage-service:10080`；`/signal-cdn/tus/*` 改写为 `/tus/*` → `tusd:1080`；`/tus/*` → `tusd:1080`；`/signal-cdn/attachments/<key>` 改写为 `/signal-cdn/<key>` → Silo；其余 `/signal-cdn`、`/signal-cdn/*` → Silo（`Host: silo:9000` path-style）。sticker/附件表单与 TUS 上传凭证由 signal-server 生成 |
| 配置 | `storageService.uri: http://storage-service:10080`、`svr2.uri: http://local-svr2:8091`（内网调用，`storageCaCertificates`/`svrCaCertificates` 保留现有测试配置）；`userAuthenticationTokenSharedSecret` 与 storage-service `authentication.key` 共享（十六进制 32 字节零值）；`cdn.baseUrl=https://signal.memorylong.com/signal-cdn`、`bucket=signal-cdn`、`endpointOverride=http://silo:9000`；`tus.uploadUri=https://signal.memorylong.com/tus`；`tus.userAuthenticationTokenSharedSecret` 与 tusd `TUS_AUTH_SECRET` 一致；`experiments.cdn3.enrollmentPercentage: 100`；附件上限 100 MiB、消息备份上限 1 GiB |
| 实现要点 | `storage-service` 启动入口渲染 `config.yml.template` 并运行 `BigtableInit`，在 emulator 创建 `contact-manifests`/`contacts`/`groups`/`group-logs` 四表及 `m`/`c`/`g`/`l` 列族；`tusd` 实现 Signal TUS 子集：HS256 JWT（`aud=attachments`、`sub=key`、`maxLen`、7 天有效期）、`Upload-Metadata filename`、`Upload-Defer-Length`、creation-with-upload、HEAD 断点/完成回退、分片 PATCH、SHA-256 校验（失败 415）、7 天过期清理，完成对象以 `<key>` 通过 SigV4 PUT 写入 Silo `signal-cdn` |
| Storage 数据 | storage-service 元数据存 `cbtemulator`（重启清空，由 `BigtableInit` 重建，不持久化）；Silo `signal-cdn` 桶持久化对象/头像/Sticker/附件；不接入 Cloud Bigtable、Cloud CDN 或第三方对象存储 |
| 范围边界 | `storage-manager`、SVRB 与云备份恢复不在本次范围；TUS 消息附件、Sticker 资源与头像上传下载纳入验收 |
| 验收 | manifest 读写/版本递增、多设备同步、Sticker 与附件上传下载、`GET /ping` 200；signal-server 删除账号时 `DELETE /v1/storage` 成功 |

## 4. 实施计划

本设计负责 Phase 0、1、4、6；Phase 2（DNS/DDNS 与地址稳定性）与 Phase 5（IPv4 兜底）见 `DESIGN-network.md` 6，Phase 3（客户端联调）见客户端设计文档。

### 4.1 Phase 0 · 端到端验证

前置：网络配置见 `DESIGN-network.md` 4；TLS 见 2.3；协议验收标准见 5.1。同 Wi-Fi 手机与主机同属 `/64`，可经公网域名走局域网路径联调。

| 步骤 | 操作 | 期望结果 |
| --- | --- | --- |
| 0.1 | `docker compose ps`；检查回环端口 | signal-server 运行，映射 `127.0.0.1:15051->50051`；`50051` 不监听 `0.0.0.0` |
| 0.2 | `docker run --rm --network service_net busybox nc -zv signal-server 50051`；本机回环 `openssl s_client -connect 127.0.0.1:15051 -servername grpc.signal.memorylong.com -alpn h2 -brief` | 容器连通；TLSv1.3 + ALPN h2，证书 CN `signal.memorylong.com` |
| 0.3 | 网络侧检查：`portproxy`、防火墙 443、外部 IPv6 TCP 可达性 | `:: 443 → 127.0.0.1 15051`；Allow 443 启用；外部 TCP 443 不超时 |
| 0.4 | 外部 `openssl s_client -connect "[<公网IPv6>]:443" -servername grpc.signal.memorylong.com -alpn h2 -brief` | `ALPN protocol: h2`；自签证书错误只说明到达 TLS 终止点，不代表链路验收通过 |
| 0.5 | h2 客户端向 `https://grpc.signal.memorylong.com/v1/websocket/` 发送 `CONNECT`，携带 `:protocol: websocket` | 被 signal-server 接收并返回合法响应或可观察连接日志，而非 400、proxy 404 或 `:protocol` 丢失 |
| 0.6 | signal-server 日志核对 | 出现 `/v1/websocket/` 连接/升级记录，源地址为 `172.28.0.1`（C21） |
| 0.7 | 伴生入口：`https://signal.memorylong.com/` 与 `GET /v1/accounts/whoami` | 现有 Cloudflare/nginx → 8080 入口可访问；whoami 返回 401 + `x-signal-timestamp` |
| 0.8 | IPv6/地址检查 | 客户端公网 IPv6 直连；DNS 为灰云 AAAA |

失败排查见 `DESIGN-network.md` 7.2、本文 6.2；Phase 0 不通过则暂停后续。

### 4.2 Phase 1 · 证书准备（已完成）

证书与客户端根槽位补丁状态见 2.3；不注册续签任务。

### 4.3 Phase 4 · 稳定性与安全

| 项 | 措施 |
| --- | --- |
| 端口暴露面 | 只放行 443；`50051` 仅回环发布（`DESIGN-network.md` 4） |
| 证书 | 有效期至 2046-12-14，不注册续签；轮换时同步客户端根证书 |
| 地址与恢复 | DDNS 日志与失败告警；光猫重启演练验证 10 分钟内恢复（C22、C27、G4） |
| 容器网络 | `signal-server` 使用 `service_net` 动态 IP 并由 Docker DNS 解析；兼容服务固定 `.9`–`.13` 确认无冲突 |
| 测试配置 | 按 C10 复核 `grpcAllowList`、测试 secrets 与 gRPC 认证边界 |
| 限流/审计 | 按 C21 评估源 IP 聚合对按 IP 限流、审计与统计的影响 |
| portproxy 持久性 | 重启后检查 `portproxy` 与 `iphlpsvc`（`DESIGN-network.md` 7.1） |

### 4.4 Phase 6 · 本地兼容服务与全功能回归

| 步骤 | 操作 | 期望结果 |
| --- | --- | --- |
| 6.1 | compose 增加 `local-svr2`、`local-directory`、`storage-service`、`cbtemulator`、`tusd` 及 2.1/2.2 的兼容服务固定 IP、卷与网络 | 全部服务启动健康，容器端口未发布到宿主机 |
| 6.2 | 更新 `config/signal-server.yml` 的 `svr2.uri`、`storageService.uri`、共享密钥/CA、`cdn.baseUrl`、`tus.uploadUri`、附件与备份上限、目录凭据 | signal-server 启动无配置校验错误；S3 仍走 `silo:9000` |
| 6.3 | nginx/入口增加 `/v1/local-svr2/`、`/v1/local-directory/`、`/v1/storage`（除 `/auth`）、`/ping`、`/v2/groups`、`/v1/groups`、`/signal-cdn/tus/`、`/signal-cdn/attachments/`、`/signal-cdn/`、`/tus/` 路由 | 公网路径分别到达对应服务；`/v2/svr/auth`、`/v2/directory/auth`、`/v1/storage/auth` 仍由 signal-server 返回凭证 |
| 6.4 | 客户端按客户端设计文档完成 `Svr2Socket`、CDSI 查询与 Storage/CDN 适配，重建并安装 staging APK | 客户端不再请求 `/v1/{mrEnclave}` 原生 enclave 或调用原生 CDSI 证明 |
| 6.5 | 按 5.1 全流程验收 | PIN 创建/恢复/错误计数、手机号联系人发现、Storage 同步、Sticker/附件上传下载与双端消息全部通过 |

## 5. 协议验收标准与状态

### 5.1 协议验收标准

| 验收项 | 标准 |
| --- | --- |
| TLS 与 ALPN | 回环或公网端点 `openssl s_client -servername grpc.signal.memorylong.com -alpn h2` 协商 TLSv1.3 + ALPN `h2`；证书细节见 2.3 |
| Extended CONNECT | h2 客户端向 `https://grpc.signal.memorylong.com/v1/websocket/` 发送 `CONNECT` 并携带 `:protocol: websocket`，被 signal-server 接收并返回合法响应或留下连接日志，而非 400、proxy 404 或 `:protocol` 丢失 |
| 服务端连接日志 | 出现 `/v1/websocket/` 连接/升级记录；源地址表现见 `DESIGN-network.md` C21 |
| 伴生入口 | `https://signal.memorylong.com/` 与 `GET /v1/accounts/whoami` 可访问，保持 Cloudflare/nginx → 8080 路径；whoami 返回 401 + `x-signal-timestamp` |
| SVR2 / PIN | `/v2/svr/auth` 返回凭证；客户端经 `/v1/local-svr2/{mrEnclave}` 完成 PIN 创建、重启后恢复、错误 PIN 剩余次数与删除；不再返回 `EnclaveNotFound` |
| 联系人发现 | `/v2/directory/auth` 返回凭证；`/v1/local-directory/lookup` 返回本地 DynamoDB 中已注册号码的 ACI/PNI；客户端可按手机号发现/添加成员 |
| Storage / Sticker / 附件 | `/v1/storage/auth` 由 signal-server 返回；Storage manifest 读写与版本、`/ping`、Sticker 与附件上传下载、`tus` 上传均成功；不再出现预期 404 |
| 客户端 | 构建、补丁、真机注册、PIN、联系人发现、Storage/Sticker 与消息验收见 `D:\Signal-Android\tools\local-signal-test\README.md` |

### 5.2 当前验收状态

- 已通过（2026-12-20）：公网 IPv6 链路、TLSv1.3 + ALPN h2、Extended CONNECT `/v1/websocket/` 200 + keepalive、真机注册/验证码/资料/账号属性、伴生入口 REST；证书与客户端根槽位补丁已落地。
- 已通过（2026-12-20，后端/隔离路由验证）：`local-svr2` 的 backup/expose/restore/错误 PIN 计数/delete/重启持久化/内部 `DELETE /v1/delete`；`local-directory` 的 lookup 与 DynamoDB 超过 100 key 分片；`storage-service` 启动创建 `contact-manifests`/`contacts`/`groups`/`group-logs` 四表及列族，`/ping` 200、manifest 读写/版本/409 冲突/`/v1/storage/read`/`DELETE /v1/storage`；`tusd` 的创建上传/延迟长度/分片 PATCH/HEAD/SHA-256 校验/Silo 写入与 `/signal-cdn/attachments/` 下载；`deploy/nginx` 模板在隔离 nginx 容器中编译通过并完成路由映射（`/v1/storage/auth`、`/v2/svr/auth`、`/v2/directory/auth` 仍回 signal-server）。兼容服务固定 IP `.9`–`.13` 且未发布宿主机端口，信号服务以新配置启动。
- 待完成（Phase 6）：显式同步宿主机 nginx 的 `deploy/nginx` 模板并 reload；客户端 SVR2/CDSI/Storage 适配；C18 全功能回归（PIN、联系人发现、Storage/Sticker、头像/群组与消息全流程）。
- 待完成（总体验收）：双账号/双端消息闭环与关闭 Wi-Fi 的移动数据完整验收（G1）；DDNS 自动更新（C22）；IPv6 前缀稳定性演练（C27）；IPv4 兜底决策（C23）。
- 2026-12-20 历史状态：降级模式下曾使用 Disable PIN 跳过 SVR2，并忽略 Storage/Sticker 404；该状态不作为最终验收结果。

## 6. 运维手册

### 6.1 日常检查

```powershell
docker ps --filter name=signal-server
docker ps --filter name=local-
docker ps --filter name=storage-service
netstat -ano | Select-String ":15051 |:50051 "
```

证书有效期与 SAN 检查见 2.3；IPv6、DNS、portproxy 与防火墙检查见 `DESIGN-network.md` 7.1。

### 6.2 故障排查

| 现象 | 可能原因 | 排查 / 处置 |
| --- | --- | --- |
| `ERR_SSL_PROTOCOL_ERROR` | ALPN 未协商 h2 或 TLS 配置错误 | `openssl s_client -connect 127.0.0.1:15051 -servername grpc.signal.memorylong.com -alpn h2` |
| `ERR_CERT_AUTHORITY_INVALID` | 自签 CA 不被系统/浏览器信任、客户端未嵌入本地根或服务端证书变更 | 检查 `/etc/signal/tls.p12`、客户端根槽位补丁与容器日志 `Loaded ... TLS contexts for domains` |
| connection refused | 容器未启动或端口未映射 | `docker ps`、`netstat -ano \| Select-String ":15051"` |
| HTTP 400（ws） | 请求经过 L7 代理导致 Extended CONNECT 丢失 | 确认 DNS-only 灰云、链路无 L7 代理（`DESIGN-network.md` 7.2） |
| HTTP 400（ws）但服务端无 CONNECT 日志 | 客户端走 IPv4/代理 fake-IP 路径，中间层提前返回 400 | 对照服务端是否出现对应 `CONNECT /v1/websocket/`；模拟器仅作界面调试，公网验收以真机 IPv6 为准 |
| 日志 `all connect attempts failed` | 客户端退避状态 | 按客户端设计文档排查 |
| 注册/PIN/SVR2 失败但 gRPC 已通 | 伴生入口异常、`local-svr2` 未启动或入口未转发 `/v1/local-svr2/` | 检查 `/v2/svr/auth`、`local-svr2` 日志与 SQLite 卷；确认客户端已改为原始 protobuf 直连，而非原生 enclave 地址 |
| `/v1/local-directory/lookup` 失败或返回空 | `local-directory` 未启动、DynamoDB 表为空或入口路径错误 | 检查容器日志、`numbers`/`accounts` 表数据与 nginx 路由；DynamoDB `-inMemory` 重启后需重新注册账号 |
| `/v1/storage/*`、sticker 返回 404 | 入口未将 `/v1/storage` 转发到 `storage-service`，或 `/signal-cdn` 未指向 Silo | 按 2.1/3.3.4 检查路径分流；确认 `storage-service` 与 `cbtemulator` 健康、Silo `signal-cdn` 桶存在 |
| Storage 写入冲突或 manifest 版本异常 | Bigtable emulator 重启清空、storage-service 与 signal-server 共享密钥不一致 | 检查 `cbtemulator` 日志与 `BigtableInit` 表创建记录、`storageService` 共享密钥；重启 `storage-service` 会自动重建表 |
| 按手机号搜索/添加成员失败 | 客户端仍走原生 libsignal CDSI 证明路径，或本地目录服务未返回条目 | 确认客户端已切到本地目录 HTTP API；原理与本地替代见架构设计 7、本文 3.3.3 |
| 附件/Sticker 上传超过大小限制 | `attachments` 上限仍为 1024 测试值或 `cdn.baseUrl`/`tus.uploadUri` 仍为占位值 | 按 2.2/3.3.4 更新 signal-server 配置并重启 |

网络侧见 `DESIGN-network.md` 7.2；客户端侧统一见 `D:\Signal-Android\tools\local-signal-test\README.md`。

### 6.3 变更后检查

1. `docker compose up -d`；确认 `local-svr2`、`local-directory`、`storage-service`、`cbtemulator`、`tusd` 与 signal-server 均运行，且兼容服务未发布宿主机端口。
2. 确认 `127.0.0.1:15051` 存在、`0.0.0.0:50051` 不存在。
3. 确认 `grpc.signal.memorylong.com` 证书正常且 `signal.memorylong.com` 现有入口未受影响；抽检 `/v1/storage/auth`、`/v1/local-directory/lookup`、`/v1/local-svr2/`、`/ping`、`/signal-cdn/`、`/signal-cdn/tus/`、`/tus/` 路由。
4. 网络配置变更时执行 `DESIGN-network.md` 7.3；客户端验证按客户端设计文档执行。
