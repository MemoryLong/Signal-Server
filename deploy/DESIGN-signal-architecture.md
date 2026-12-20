# Signal-Server 架构与协议边界设计

- 文档版本：v1.3
- 更新日期：2026-12-20
- 设计边界：上游 Signal-Server 服务端架构、`8080`/`50051` 端口分工、gRPC 与 HTTP/2 Extended CONNECT、WebSocket 协议及上游 CDSI/SGX/DCAP 证明原理（本地部署跳过硬件与 Intel 认证）。
- 配套文档：宿主机网络见 `DESIGN-network.md`；自部署、缺口与协议验收见 `DESIGN-selfhost-deployment.md`；客户端见 `D:\Signal-Android\tools\local-signal-test\README.md`。

## 1. 范围与协议契约

### 1.1 上游双端口

上游 Signal-Server 同时监听 `8080`（Jetty HTTP REST + HTTP/1.1 WebSocket）和 `50051`（Omnibus gRPC + h2 Extended CONNECT，经 `grpc.websocketPort: 8080` 路由回 Jetty）。本设计不改变该双端口模型，`50051` 必须保留并作为公网 gRPC 入口。

### 1.2 域名职责

- `grpc.signal.memorylong.com`：承载 libsignal 原生 gRPC / HTTP/2 Extended CONNECT；要求端到端 HTTP/2，TLS 在 signal-server 终止，链路不得经过会终止 HTTP/2 的 L7 代理。
- `signal.memorylong.com`：承载现有 REST、CDN、Storage 与伴生入口；具体入口路径见 `DESIGN-network.md` 与部署设计。

### 1.3 非目标

本设计只描述上游协议/架构与上游证明原理；CDSI、SVR2、Storage 等本地非 enclave 兼容服务实现见部署设计 3.3，SVRB/云备份不在本次范围；不提供假 stub。宿主机网络与公网入口、compose、TLS/PKCS12、secrets、部署步骤与客户端补丁实现不在本文档范围。

## 2. 目标架构

### 2.1 架构图

```mermaid
flowchart TB
  subgraph Client["signal-android 客户端（patched libsignal）"]
    C1["libsignal 原生 gRPC / HTTP/2<br/>RFC 8441 Extended CONNECT"]
    C2["REST / HTTP/1.1 + Signal WebSocket<br/>伴生入口调用"]
  end

  subgraph Entry["协议入口"]
    E1["grpc.signal.memorylong.com<br/>TLS 1.3 + ALPN h2"]
    E2["signal.memorylong.com<br/>HTTPS REST / 伴生入口"]
  end

  subgraph SS["signal-server"]
    O["OmnibusH2Server :50051<br/>gRPC 服务 + Extended CONNECT 路由"]
    J["Jetty :8080<br/>三套 Jersey environment<br/>HTTP REST + /v1/websocket/"]
    O -->|gRPC 路由| O1["gRPC 服务"]
    O -->|Extended CONNECT<br/>/v1/websocket/| J
  end

  subgraph Deps["服务端依赖"]
    DDB["DynamoDB"]
    FDB["FoundationDB"]
    RDS["Redis"]
    S3["S3 对象存储"]
  end

  C1 -->|gRPC / Extended CONNECT| E1
  E1 -->|TLS 终点| O
  C2 -->|REST / WS| E2
  E2 -->|8080| J
  SS --> DDB
  SS --> FDB
  SS --> RDS
  SS --> S3
```

### 2.2 协议原则

Extended CONNECT 通过 `:protocol` 伪头携带 WebSocket 升级语义，要求端到端 HTTP/2。TLS 必须在 signal-server 终止，链路中间只允许 L4 TCP 转发，不经过任何 L7 终止点。宿主机网络与入口实现见 `DESIGN-network.md`。

## 3. 端口与承载

- `8080`：Jetty 应用端口，装配三套 Jersey environment，提供 HTTP REST 与 HTTP/1.1 WebSocket。
- `50051`：Omnibus HTTP/2 入口，承载 gRPC 服务，并将 Extended CONNECT `/v1/websocket/` 路由回 `8080` 的 Jetty WebSocket Servlet。
- `50051` 仅接受 TLSv1.3 + ALPN `h2`，不启用 h2c；`8080` 应用端口按上游配置提供 HTTP。具体配置键与取值见 `DESIGN-selfhost-deployment.md` 2.2。

## 4. 8080 三套 Jersey environment

### 4.1 总览

| environment | 挂载入口 | 路由数量 | 认证与连接管理 | 空闲约束 |
| --- | --- | --- | --- | --- |
| HTTP | Jetty 普通 HTTP 请求 | 109 | `AuthDynamicFeature(BasicCredentialAuthFilter<AuthenticatedDevice>)` + `AuthValueFactoryProvider` | 由 HTTP 服务端连接配置决定 |
| 聊天 WebSocket | `/v1/websocket/` | 111 = 109 公共路由 + `KeepAliveController` 2 路由 | upgrade 时由 `WebSocketAccountAuthenticator` 校验 `Authorization: Basic`；`AuthenticatedConnectListener` / `WebSocketConnection` 管理连接 | `WebSocketEnvironment` 90 秒 |
| provisioning WebSocket | `/v1/websocket/provisioning/` | 2（仅 `KeepAliveController`） | 无用户认证，由 `ProvisioningConnectListener` 处理 | `WebSocketEnvironment` 60 秒；监听器计时器 90 秒 |

### 4.2 公共 Controller 注册面

28 个公共 Controller 的同一实例同时注册到 HTTP 与聊天 WebSocket environment，因此两者 JAX-RS 路由集合完全一致，共 109 条。具体路由由 Controller 注解及启动时 Dropwizard 资源列表确定。

- HTTP environment 不注册 `KeepAliveController`，`/v1/keepalive` 与 `/v1/keepalive/provisioning` 不在 HTTP 路由中。
- 聊天 WebSocket environment 注册完整 `KeepAliveController`，可通过 WebSocket envelope 访问上述路径。
- provisioning environment 仅注册这两条 `KeepAliveController` 路由。

### 4.3 过滤器、认证与异常映射差异

三套 environment 共享 18 个异常映射器（日志、限流、设备上限、注册、购买、备份、JSON、MFA 等）；`JettyHttpExceptionMapper` 仅注册到 HTTP environment。

| 组件 | HTTP | 聊天 WebSocket | provisioning WebSocket |
| --- | --- | --- | --- |
| `BufferingInterceptor` / `RestDeprecationFilter` | 是 | 否 | 否 |
| `VirtualExecutorServiceProvider` | 是 | 是 | 否 |
| `RateLimitByIpFilter` / `RequestStatisticsFilter` | 是 | 是 | 否 |
| `MultiRecipientMessageProvider` | 是 | 是 | 否 |
| `MetricsApplicationEventListener` | 否 | 是 | 是 |
| `AuthDynamicFeature` / `BasicCredentialAuthFilter` | 是 | 否 | 否 |
| `WebSocketAccountAuthenticator` | 不适用 | 是（upgrade 时） | 否 |
| `IdlePrimaryDeviceAuthenticatedWebSocketUpgradeFilter` | 不适用 | 是 | 否 |
| `AuthenticatedConnectListener` | 不适用 | 是 | 否 |
| `ProvisioningConnectListener` | 不适用 | 否 | 是 |
| `KeepAliveController` | 否 | 是 | 是 |
| `TimestampResponseFilter` | 是 | 是 | 是 |

`JettyWebSocketServletContainerInitializer` 另在两个 WebSocket Servlet 上注册 `TimestampResponseFilter`、`RemoteAddressFilter`、`RemoteDeprecationFilter`；`RequestBodySizeLimitHandler` 作用于应用端口请求。`ExternalRequestFilter` 仅在配置非空 `paths` 时挂载。消息大小上限与 `permessage-deflate` 来自 `WebSocketConfiguration`。

## 5. Signal WebSocket 协议

两个 WebSocket 路径均使用 `WebSocketResourceProviderFactory` 处理 Signal protobuf 信封，而非 JSON。

- `WebSocketMessage`：顶层消息，`type` 为 `REQUEST` 或 `RESPONSE`，携带 `request` 或 `response`。
- `WebSocketRequestMessage`：`verb`、`path`、`body`、重复 `headers`、`id`。
- `WebSocketResponseMessage`：`id`、`status`、`message`、重复 `headers`、`body`。
- `REQUEST` 按 `verb + path` 分发给当前 environment 的 Jersey Controller，响应以相同 `id` 的 `RESPONSE` 返回；body 由对应 Jersey provider 解析/序列化。

### 5.1 聊天 WebSocket 服务端推送

已认证的 `WebSocketConnection` 订阅账号/设备消息流，服务端主动发送两类 `REQUEST`：

| 推送路径 | body | 客户端响应与服务端语义 |
| --- | --- | --- |
| `PUT /api/v1/message` | `MessageProtos.Envelope` protobuf | 客户端以相同 `id` 返回 `RESPONSE`，2xx 视为成功；服务端据此确认消息并按 envelope 决定是否发送 delivery receipt |
| `PUT /api/v1/queue/empty` | 空 | 通知队列已空，不等待业务响应完成后续消息处理 |

关闭语义：正常停止 `1000 / OK`；同一账号/设备冲突连接时旧连接 `4409 / Connected elsewhere`；聊天与 provisioning 空闲超时分别为 90 秒与 60 秒。

### 5.2 provisioning WebSocket 与旧版配对链路

`/v1/websocket/provisioning/` 没有用户认证、`RateLimitByIpFilter` 或聊天连接监听器；仅注册 `KeepAliveController`，实际帧由 `ProvisioningConnectListener` 处理：

1. Upgrade 后服务端生成 16 字节随机 provisioning address（URL-safe Base64），发送 `REQUEST PUT /v1/address`，body 为 `MessageProtos.ProvisioningAddress` protobuf。
2. 主设备调用 `PUT /v1/provisioning/{destination}`（`ProvisioningController`），服务端通过 pub/sub 交给对应监听器。
3. 监听器向新设备发送 `REQUEST PUT /v1/message`，随后以 `1000 / Closed` 关闭连接。
4. 90 秒内未完成时以 `1000 / Timeout` 关闭。

这是旧版 HTTP/WebSocket provisioning 协议；上游较新的 gRPC provisioning 使用 `ProvisioningAnonymous.OpenProvisioningSession`、`Provisioning.GetProvisioningPublicKey`、`Provisioning.SendProvisioningMessage` 与 Redis 公钥会话，与上述帧不是逐方法对应。

## 6. 50051 gRPC / Omnibus 与 8080 能力对照

`50051` 的 gRPC 方法与 Extended CONNECT `/v1/websocket/` 均由 `OmnibusH2Server` 处理。下表用于接口解析与排障；当前保留 gRPC 入口。「等价」指能力可由 HTTP REST 或 Signal WebSocket 完成，不表示报文逐字段相同。

| gRPC service | 8080 HTTP/WebSocket 承载 | 说明 |
| --- | --- | --- |
| `KeyTransparencyQueryService` | `/v1/key-transparency/*` | 完整等价 |
| `Accounts` | `/v1/accounts/*`、`/v2/accounts/*`、`GET /v1/accounts/whoami` | 大部分等价；例外见 6.1 |
| `AccountsAnonymous` | `HEAD /v1/accounts/account/{identifier}`、`/v1/accounts/username_hash/*`、`/username_link/*` | 完整等价 |
| `Attachments` | `GET /v4/attachments/form/upload`、`GET /v1/sticker/pack/form/{count}` | 完整等价 |
| `Backups`、`BackupsAnonymous` | `/v1/archives*` | 完整等价 |
| `CallQuality` / `Calling` | `PUT /v1/call_quality_survey`、`GET /v2/calling/relays` | 完整等价 |
| `Challenge` | `PUT /v1/challenge`、`POST /v1/challenge/push` | 完整等价 |
| `Credentials` | `/v2/directory/auth`、`/v1/payments/auth`、`/v1/storage/auth`、`/v2/{backup\|svr}/auth`、`/v1/certificate/*`、`POST /v1/call-link/create-auth` | 大部分等价；content proxy token 方法为 gRPC-only |
| `CredentialsAnonymous` | `POST /v2/svr/auth/check` | 完整等价 |
| `Devices` | `/v1/devices*`、`PUT /v1/accounts/name`、`PUT/DELETE /v1/accounts/{apn,gcm}`、`PUT /v1/devices/capabilities` | 除 `ChangeDevicePassword` 外等价；`ClearPushToken` 语义不同 |
| `Donations` / `OneTimeDonations` | `/v1/donation/*`、`/v1/subscription/boost/*` | 完整等价 |
| `Keys`、`KeysAnonymous` | `GET/PUT /v2/keys`、`POST /v2/keys/check`、`GET /v2/keys/{identifier}/{device_id}` | 完整等价 |
| `LoginPurchase` | `POST /v1/login-purchase/receipt_credentials` | 完整等价 |
| `Messages`、`MessagesAnonymous` | 发送 `PUT /v1/messages/{destination}`、`/multi_recipient`；举报 `POST /v1/messages/report/{source}/{messageGuid}` | 发送等价；`GetMessages` 双向流由 Signal WebSocket `/api/v1/message`、`/api/v1/queue/empty` 承载，无 `dropStories` 参数 |
| `Payments` | `GET /v1/payments/conversions` | 完整等价 |
| `ProductConfiguration` | `GET /v1/subscription/configuration` | 能力等价，响应结构不同 |
| `Profile`、`ProfileAnonymous` | `/v1/profile*` | 部分等价：REST 提供 legacy v1 profile；v2 profile 与完整头像生命周期为 gRPC-only |
| `Provisioning`、`ProvisioningAnonymous` | `PUT /v1/provisioning/{destination}` + `/v1/websocket/provisioning/` | 协议不同，非逐方法等价 |
| `RemoteConfiguration` | `GET /v2/config` | 配置读取等价；`GetBadges` 无独立 REST 路由 |
| `Subscriptions` | `/v1/subscription/{subscriberId}*` 等 | 完整等价（按支付处理器可用） |
| `AuthService`、`RegistrationService` | 无公网路由 | 内部认证注解 / 出站依赖，非入站 gRPC 服务 |

### 6.1 仅经 50051 gRPC 提供的能力

- `Accounts.GetCapabilities`、`Accounts.SetZkCredentialKey`。
- MFA/TOTP/WebAuthn 操作：`GenerateTotpKey`、`ConfirmTotpKey`、`StartWebAuthnRegistration`、`FinishWebAuthnRegistration`、`ListMfaKeys`、`SetMfaKeyMetadata`、`RemoveMfaKey`、`StartMfaVerification`、`FinishMfaVerification`。
- `Devices.ChangeDevicePassword`。
- `Credentials.GetContentProxyTokenKey`、`Credentials.GetContentProxyTokens`（受 `contentProxyTokens.enabled` 控制，默认关闭）。
- v2 profile 及头像生命周期：`Profile.SetProfile`、`GetProfile`（v2）、`GetAvatarCredential`、`ProfileAnonymous.GetAvatarUploadForm`、`ExtendAvatarTTL`、`DeleteAvatar`、`Profile.SetV1Avatar`。
- `RemoteConfiguration.GetBadges` 独立接口。
- 新版 gRPC provisioning 会话：`ProvisioningAnonymous.OpenProvisioningSession`、`Provisioning.GetProvisioningPublicKey`；`SendProvisioningMessage` 传输与旧版 REST provisioning 不等价。

## 7. CDSI 独立服务与 SGX/DCAP 证明原理

> 本地自部署不采用本节上游 SGX/DCAP 证明链，替代实现见部署设计 3.3；以下仅说明上游协议原理。

CDSI（Contact Discovery Service）是与 Signal-Server 平行的独立服务，由 Java host 和运行在 Intel SGX enclave 中的 C 代码组成，上游为 `signalapp/ContactDiscoveryService-Icelake`。`libsignal` 原生库强制完成以下链路且无运行时开关：

1. 客户端连接 CDSI WebSocket；
2. 服务端 enclave 生成 SGX evidence / endorsements；
3. 客户端校验 Intel 证书链、CRL、Quoting Enclave 身份与 TCB 状态；
4. 客户端比对 Quote 中的 `MRENCLAVE` 与编译期常量 `ENCLAVE_ID_CDSI_STAGING`；
5. 校验通过后，以 attestation claims 中的公钥完成 Noise 握手并执行查询。

### 7.1 组件与职责

| 组件 | 职责 | 与 Signal-Server 关系 |
| --- | --- | --- |
| Signal-Server | `GET /v2/directory/auth` 发放 CDSI 短期凭证 | 仅提供凭证接口，不包含 CDSI 查询与 enclave |
| CDSI host（Java/Micronaut） | 接收 WebSocket；校验凭证；限流；JNI 调用 enclave；加载目录数据 | 独立部署的 host 服务 |
| CDSI enclave（C/SGX） | ORAM 隐私查询；生成 attestation evidence 与 Noise 会话 | 运行于 SGX enclave |
| Intel SGX 平台/QE/PCS | 生成 Quote；提供 PCK、TCB Info、QE Identity、CRL 等 | 外部硬件与证明基础设施 |
| libsignal 客户端 | 校验 Quote 与 `MRENCLAVE`、建立 Noise 通道、解析响应 | 原生代码内置校验 |

### 7.2 SGX 与 DCAP 证明链

- Enclave 加载时由处理器度量并产出 `MRENCLAVE`（代码与初始数据指纹）、`MRSIGNER`（发布方）、ISV Product ID/Security Version、DEBUG 标志等。二进制、配置或构建变化都会改变 `MRENCLAVE`。
- 客户端固定校验 `MRENCLAVE`；服务端 enclave 度量值必须与客户端预期一致，或修改客户端校验逻辑。
- 握手时 enclave 生成临时公钥并作为 `pk` claim 参与 `report_data` 绑定，返回 `ClientHandshakeStart` 中的 `evidence`（SGX Quote）与 `endorsements`。客户端重新计算并比对 claims 哈希，拒绝 DEBUG enclave。
- Quote 由平台 Quoting Enclave（QE）使用 Intel 签发的 PCK 私钥签名；PCK 证书链锚定 Intel SGX Root CA，还需依据 Intel TCB Info、QE Identity 与 CRL 判断平台 TCB 与 QE 是否可信、未吊销。

| DCAP 材料 | 作用 |
| --- | --- |
| SGX Quote（evidence） | 包含 `MRENCLAVE`、属性、`report_data`、QE 报告、认证密钥及 PCK 证书链 |
| TCB Info / QE Identity | Intel 签名的平台 TCB 状态与合法 QE 度量/版本 |
| PCK CRL / Intel Root CA CRL | 证书吊销列表 |
| PCK / TCB / QE 证书链 | 验证到 Intel SGX Root CA 的签名链 |

`libsignal` 在 `rust/attest/src/dcap.rs` 校验签名链、吊销、QE 合法性、TCB 状态与 enclave 度量，并检查有效期、DEBUG 标志与 claims 哈希。

### 7.3 客户端校验时序

```mermaid
sequenceDiagram
    participant C as Signal-Android / libsignal
    participant H as CDSI host (Java)
    participant E as CDSI enclave (SGX)
    participant P as Intel PCS / PCCS

    C->>H: WSS /v1/<mrenclave>/discovery<br/>携带 /v2/directory/auth 凭证
    H->>E: JNI 创建 client / handshake
    E->>E: 生成 enclave 公钥 + claims
    E->>E: 生成 SGX evidence
    H->>P: 获取/刷新 TCB Info、QE Identity、CRL
    P-->>H: DCAP collateral
    H-->>E: 传入 collateral
    E-->>C: ClientHandshakeStart(evidence, endorsements)
    C->>C: 校验证书链 / CRL / QE / TCB / MRENCLAVE / claims
    C<->>E: Noise NK/HFS 握手
    C->>E: Protobuf 查询请求
    E-->>C: 查询响应
```

`libsignal` 在 `rust/net/src/env.rs` 编译了 staging CDSI 端点（host `cdsi.staging.signal.org`、TLS 1.3、HTTP/1.1 WebSocket、`ENCLAVE_ID_CDSI_STAGING`）；`rust/attest/src/cds2.rs` 解析 `ClientHandshakeStart` 并调用 `Handshake::for_sgx`。校验失败对应 `failure to attest remote enclave`、`expected mrenclave ... was ...`、`TCB contains unmitigated unaccepted advisory ids`、`Application enclave in debug mode`。

### 7.4 上游依据

- `signalapp/ContactDiscoveryService-Icelake`（Java host + C SGX enclave）；旧版 `ContactDiscoveryService` 已归档。
- `signalapp/libsignal`：`rust/net/src/env.rs`（CDSI 端点与 `ENCLAVE_ID_CDSI_STAGING`）、`rust/net/src/cdsi.rs`（连接与查询协议）、`rust/attest/src/cds2.rs`（SGX 握手）、`rust/attest/src/dcap.rs` 与 `rust/attest/src/dcap/endorsements.rs`（DCAP 校验与 collateral）。
