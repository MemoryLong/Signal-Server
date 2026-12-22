# Signal-Server 公网入口网络设计

- 文档版本：v1.2
- 更新日期：2026-12-22
- 设计边界：宿主机网络、公网 IPv6、DNS/DDNS、portproxy、防火墙、地址选择与网络排障。
- 配套文档：服务端协议见 `DESIGN-signal-architecture.md`；容器与证书见 `DESIGN-selfhost-deployment.md`；客户端见 `D:\Signal-Android\tools\local-signal-test\README.md`。

## 1. 范围与入口

运行环境为 Windows 宿主机 + Docker Desktop（WSL2），无公网 IPv4，家宽具备公网 IPv6 前缀 `2409:8a55:2c23:5f00::/64`。

| 域名 | 职责 | 网络路径 |
| --- | --- | --- |
| `grpc.signal.memorylong.com` | libsignal 原生 gRPC / HTTP/2 Extended CONNECT | DNS-only AAAA → 公网 IPv6 TCP 443 → 宿主机 `portproxy` → `127.0.0.1:15051` → 容器 `50051` |
| `signal.memorylong.com` | REST、CDN、Storage 及伴生入口 | 保持现有 Cloudflare + nginx → `signal-server:8080`，本设计不修改 |

目标：公网 IPv6 经 L4 转发到达 `signal-server:50051`，由 signal-server 终止 TLS；不改变上游 `8080` + `50051` 双端口模型。

非目标：IPv4-only 兼容（可选 Phase 5）、高可用、多活、CDN、客户端补丁、CDSI/SVR 等独立服务实现。

## 2. 方案与约束

采用「IPv6 直连 + `portproxy` L4 透传」。Cloudflare Spectrum / nginx L7 gRPC 终止被排除：Extended CONNECT 的 `:protocol` 伪头要求端到端 HTTP/2，L7 终止会破坏协议语义（见 `DESIGN-signal-architecture.md` 2.2）。

### 2.1 端口与转发约束

1. 宿主机公网 `443` 统一由 `portproxy`（`v6tov4`，纯 TCP）监听并转发到 `127.0.0.1:15051`。
2. 宿主机 `127.0.0.1:50051` 被 weaviate 占用，因此 signal-server 容器 `50051` 只发布到 `127.0.0.1:15051:50051`。
3. `50051` 不发布到 `0.0.0.0`，也不使用 Docker 直接发布 `443:50051`；保持独立回环转发层与最小暴露面。
4. 中间层只做 TCP 字节转发，不解密 TLS；公网入口不得经过任何终止 HTTP/2 的代理。
5. `portproxy` 依赖 Windows IP Helper 服务（`iphlpsvc`）。

### 2.2 宿主机网络约束

- **禁止在 WLAN 上重建 Hyper-V 外接虚拟交换机**：Wi-Fi 场景下 IPv6 NDP 代理不作用于 `vEthernet`，外部回包会因目的 MAC 不匹配被丢弃，表现为 TCP 443 超时。虚拟机如需联网，使用内部交换机，或待有线网卡可用后再建有线的外接交换机。
- `dbserver`、`webserver` 虚拟机保持关机且未接入网络，不影响 signal-server 入口。
- 本机 Clash Verge/mihomo Meta TUN 可能占用 IPv6 默认路由并启用 fake-IP DNS；其结果只代表本机代理路径，公网可达性必须以外部 DoH、移动网络或 `WLAN` 接口实际地址/默认路由为准。
- 光猫 IPv6 SPI 防火墙必须保持关闭。光猫 `http://192.168.1.1` 普通账号页面仅提供 IPv4 防火墙选项，IPv6 入站依赖关闭 SPI 防火墙。

### 2.3 容器内部 DNS（127.0.0.11）

`signal.memorylong.com` 的 nginx 运行在加入用户自定义网络 `service_net` 的容器中，其 upstream 通过 Docker 内置 DNS 按服务名动态解析：

- `127.0.0.11` 是 Docker 在每个用户自定义网络容器的 loopback 命名空间内提供的嵌入式 DNS 地址（端口 53），只在该容器内部可达。
- 它不是 Docker IPAM 在 `service_net` 上分配的地址，不会与 `172.28.0.x` 容器 IP 冲突，也不暴露到宿主机或局域网。
- `deploy/nginx/signal.conf` 使用 `resolver 127.0.0.11 valid=10s ipv6=off;` 与 `server <service>:<port> resolve;`，按 Compose 服务名解析 upstream；单个服务不可解析时仅对应路由返回 `502`，不阻止 nginx 启动，其他路由不受影响。
- upstream `resolve` 参数要求 nginx ≥ 1.27.3；当前 nginx 容器为 1.30.9。
- 该地址仅适用于 Docker 容器内；若 nginx 直接运行在 Windows 宿主机上，`127.0.0.11` 不可用，需改用宿主机实际 DNS。

## 3. 网络拓扑与数据流

### 3.1 网络拓扑图

```mermaid
flowchart TB
  C["客户端<br/>grpc.signal.memorylong.com"]
  C2["客户端<br/>signal.memorylong.com"]
  D["DNS-only AAAA（灰云，TTL 300）<br/>返回稳定 /64 地址"]
  CF["Cloudflare 边缘<br/>signal.memorylong.com 代理"]

  subgraph Home["家庭网络"]
    R["光猫路由一体机 ZTE F7615MV30<br/>192.168.1.1 / fe80::1<br/>IPv6 SPI 防火墙关闭"]
  end

  subgraph Host["Windows 宿主机（WLAN 直连）"]
    W["Intel Wi-Fi 6 AX101<br/>IPv4 192.168.1.158<br/>IPv6 2409:8a55:2c23:5f00:8d80:3c33:bfca:7b8a/64<br/>::/0 → fe80::1"]
    FW["Windows 防火墙<br/>Allow Signal 443 IPv6"]
    PP["portproxy（v6tov4）<br/>[::]:443 → 127.0.0.1:15051"]
    DK["Docker Desktop 回环发布<br/>127.0.0.1:15051 → 容器 50051"]
    subgraph DockerNet["Docker 容器网络（service_net）"]
      NG["nginx 容器<br/>signal.memorylong.com 入口分流<br/>resolver 127.0.0.11"]
      CDNS["Docker 内置 DNS 127.0.0.11<br/>容器 loopback，仅容器内部可达<br/>非 service_net IPAM 地址"]
      SVC["service_net 上游<br/>signal-server:8080 / 兼容服务"]
    end
  end

  SS["signal-server :50051<br/>TLS 1.3 + ALPN h2 终点"]

  C -.->|解析 AAAA| D
  C -->|公网 IPv6 TCP 443| R
  R -->|Wi-Fi| W
  W --> FW
  FW -->|放行 TCP 443| PP
  PP -->|纯 TCP 转发| DK
  DK --> SS
  C2 -->|HTTPS| CF
  CF -->|回源| NG
  NG -.->|按服务名动态解析| CDNS
  NG -->|HTTP / WebSocket| SVC
```

### 3.2 数据流与 L4 边界

| 链路阶段 | 处理 | 是否解析 TLS |
| --- | --- | --- |
| 客户端 → 公网 IPv6:443 | 运营商与家庭公网转发 | 否 |
| 光猫 → WLAN 宿主机 | IPv6 路由，光猫 SPI 防火墙关闭 | 否 |
| WLAN → portproxy | 防火墙放行 443，`v6tov4` 转发 | 否 |
| portproxy → Docker 回环端口 | 127.0.0.1:15051 → 容器 50051 | 否 |
| signal-server | TLS 1.3 + ALPN h2 终止，gRPC 与 Extended CONNECT 进入应用层 | 是（终点） |

L4 转发的已知副作用：`portproxy` + Docker Desktop 端口映射使服务端看到的客户端源 IP 固定为容器桥网关 `172.28.0.1`，影响审计与按 IP 限流（C21）。

## 4. 宿主机配置

### 4.1 portproxy

```powershell
netsh interface portproxy delete v6tov4 listenport=443 listenaddress=::
netsh interface portproxy add v6tov4 listenport=443 listenaddress=:: connectport=15051 connectaddress=127.0.0.1
```

验收：`netsh interface portproxy show v6tov4` 显示 `:: 443 -> 127.0.0.1 15051`。

### 4.2 防火墙

```powershell
New-NetFirewallRule -DisplayName "Allow Signal 443 IPv6" `
  -Direction Inbound -Protocol TCP -LocalPort 443 -Action Allow

Get-NetFirewallRule -DisplayName "*Signal*" | Format-Table DisplayName,Direction,Action,Enabled
```

`50051` 仅回环发布，公网接口无监听；入站默认阻止已覆盖其他端口，无需额外 Block 规则。

### 4.3 IPv6 地址选择

保留 Windows IPv6 隐私扩展，不修改 `randomizeidentifiers` / `privacy`。网卡同时存在稳定 `/64` 地址与临时 `/128` 地址；公网入口、DNS 与 DDNS 只使用稳定 `/64` 地址。

```powershell
Get-NetIPAddress -AddressFamily IPv6 |
  Where-Object { $_.IPAddress -like "2409:*" } |
  Format-Table InterfaceAlias,IPAddress,PrefixLength -AutoSize
```

当前稳定地址：`2409:8a55:2c23:5f00:8d80:3c33:bfca:7b8a`。DDNS 按接口与 `PrefixLength -eq 64` 过滤。

### 4.4 DNS 记录

| 类型 | 名称 | 内容 | 代理 |
| --- | --- | --- | --- |
| AAAA | `grpc.signal.memorylong.com` | `2409:8a55:2c23:5f00:8d80:3c33:bfca:7b8a`（稳定 `/64`） | DNS only（灰云，TTL 300） |

不得存在同名 CNAME/A 记录或 `2606:4700:...` 边缘地址。验证使用外部 DoH 或手机网络，预期返回 `2409:...`；不要使用本机 fake-IP DNS 结果。

### 4.5 DDNS 脚本

实现要求：

- `CF_API_TOKEN`、`CF_ZONE_ID` 来自环境变量或受 ACL 保护的文件，不写入脚本或仓库。
- 先按 `type=AAAA&name=grpc.signal.memorylong.com` 查询记录；若存在同名 CNAME，先 DELETE 再 POST。
- 记录已匹配当前稳定 `/64` 且 `proxied=false` 时直接退出；值变化时 PATCH，不存在时 POST。
- 失败写日志并返回非零退出码；计划任务每 5 分钟执行，System 账户需使用系统级变量或受保护配置文件。

```powershell
$zoneId = $env:CF_ZONE_ID
$token  = $env:CF_API_TOKEN

$ip6 = (Get-NetIPAddress -AddressFamily IPv6 -InterfaceAlias "WLAN" |
        Where-Object { $_.IPAddress -like "2409:*" -and $_.PrefixLength -eq 64 } |
        Select-Object -First 1).IPAddress
if (-not $ip6) { Write-Error "no stable global IPv6 address"; exit 1 }

$headers = @{ Authorization = "Bearer $token" }
$base = "https://api.cloudflare.com/client/v4/zones/$zoneId/dns_records"
$existing = (Invoke-RestMethod -Headers $headers -Uri "$base?type=AAAA&name=grpc.signal.memorylong.com").result

if ($existing -and $existing.content -eq $ip6 -and -not $existing.proxied) { exit 0 }

$body = @{ type = "AAAA"; name = "grpc.signal.memorylong.com"; content = $ip6; ttl = 300; proxied = $false } |
  ConvertTo-Json -Compress

if ($existing -and $existing.type -eq "AAAA") {
  Invoke-RestMethod -Method PATCH -Uri "$base/$($existing.id)" -Headers $headers `
    -ContentType "application/json" -Body $body | Out-Null
} else {
  if ($existing) { Invoke-RestMethod -Method DELETE -Uri "$base/$($existing.id)" -Headers $headers | Out-Null }
  Invoke-RestMethod -Method POST -Uri $base -Headers $headers `
    -ContentType "application/json" -Body $body | Out-Null
}
```

当前未部署计划任务，AAAA 仍手工维护（C22）。

## 5. 缺口与风险

### 5.1 网络缺口

| 编号 | 缺口 / 待验证项 | 依据 / 处置 | 状态 |
| --- | --- | --- | --- |
| C21 | 服务端源 IP 固定为容器桥网关 `172.28.0.1` | 影响审计与按 IP 限流；当前接受，部署 Phase 4 复核限流/统计策略 | 已确认（接受） |
| C22 | DDNS 自动更新未实现 | 当前 AAAA 人工维护；按 4.5 部署计划任务并做重启演练 | 待实施 |
| C23 | IPv4-only 兜底方案未确定 | 可选 VPS IPv4 L4 转发，或明确不支持 IPv4（见 6.2） | 待确定 |
| C27 | IPv6 前缀长期稳定性未验证 | 家宽前缀可能随重拨变化；部署 Phase 4 做光猫重启演练，DDNS 负责同步 | 待验证 |

其他能力与部署缺口见 `DESIGN-selfhost-deployment.md` 3.1、3.3。

### 5.2 C21 备选方案

| 方案 | 保留源 IP | 说明 |
| --- | --- | --- |
| nginx stream / HAProxy + PROXY protocol v2 | 是 | 接管 `[::]:443`，转发至 `127.0.0.1:15051` 并附加 PPv2；signal-server Omnibus 与 Jetty 均支持还原远端地址 |
| Linux nftables / iptables DNAT | 是 | 原生 Linux 宿主或桥接网卡 Linux VM 上最彻底 |
| Docker 直接发布 `443:50051` 或当前应用层方案 | 否 | Docker Desktop 端口发布仍通常呈现网关地址 |

### 5.3 网络风险

| 编号 | 风险 | 影响 | 概率 | 对策 |
| --- | --- | --- | --- | --- |
| R1 | 运营商封 443 | 服务不可达 | 低 | 换端口需 patch 客户端 |
| R2 | IPv4-only 用户不可达 | 部分用户无法使用 | 高 | Phase 5 兜底（见 6.2） |

R3（Docker Desktop 网络不稳定）见 `DESIGN-selfhost-deployment.md` 3.2。

## 6. 实施与验收

### 6.1 Phase 2 · DNS 与地址稳定性

1. 确认 DDNS 只选择 `WLAN` 上 `PrefixLength -eq 64` 的稳定地址。
2. 部署 5 分钟计划任务，验证前缀变化或记录被改后自动恢复为 DNS-only AAAA。
3. 清理遗留 CNAME/通配符冲突，确保只有精确 AAAA 记录。

### 6.2 Phase 5 · IPv4 兜底（可选）

可选 Oracle Cloud Always Free 或商业 VPS 作为 L4 中转：只做 TCP `stream` 透传，不在中转机终止 TLS。DNS 配置 `AAAA → 源站 IPv6` + `A → 中转机 IPv4`。若家宽入站 IPv6 不可用，可由 VPS 接收 IPv4，再通过反向隧道（frp、ssh `-R`）转发到 `127.0.0.1:15051`；需评估延迟、成本及 DNS/架构调整。

### 6.3 网络验收

- `portproxy` 为 `:: 443 → 127.0.0.1 15051`；`50051` 仅回环发布；防火墙仅放行 443。
- 外部 DoH 查询 AAAA 返回稳定 `/64`、灰云 DNS-only，无 CNAME/A/`2606:4700:...`。
- 外部节点 TCP 443 可达；TLS/ALPN 与 Extended CONNECT 验收见 `DESIGN-selfhost-deployment.md` Phase 0 与 5.1。
- `WLAN` 直连，`ms_tcpip`/`ms_tcpip6` 启用，默认路由 `::/0 → fe80::1`；不得以 Clash TUN/fake-IP 结果代替公网判断。

## 7. 运维与排障

### 7.1 日常巡检

检查 DNS AAAA、`portproxy`、防火墙规则与 WLAN IPv6 默认路由，命令见第 4 节；容器、证书与端口监听检查见 `DESIGN-selfhost-deployment.md` 6.1。

### 7.2 故障排查

| 现象 | 可能原因 | 排查 / 处置 |
| --- | --- | --- |
| 客户端 connection timeout | IPv6 不可达、前缀变化、防火墙未放行 | 外部 DoH 查 AAAA；检查 `portproxy` 与防火墙规则 |
| 外部 TCP 443 超时且 WLAN 无入站 SYN | 光猫 IPv6 SPI 防火墙开启；或 WLAN 上误建 Hyper-V 外接交换机 | 关闭 SPI 防火墙；`Get-VMSwitch` 确认无 WLAN 外接交换机；确认 `ms_tcpip`/`ms_tcpip6` |
| 本机访问结果与公网矛盾 | Clash TUN 占用 IPv6 默认路由或 fake-IP DNS | 检查 WLAN `::/0` 与 `Find-NetRoute`；改用外部 DoH/手机验证 |
| `wrong version number` / 非 TLS 响应 | portproxy 指向明文服务 | 确认目标为 `127.0.0.1:15051`，非 `50051` |
| HTTP 400（ws） | 链路经过 L7 代理导致 Extended CONNECT 丢失 | 确认 DNS 灰云、无 L7 代理；详见部署设计 6.2 |
| 重启后全站不可达 | portproxy 或防火墙规则丢失 | 检查 `portproxy show v6tov4`、防火墙规则与 `iphlpsvc` |

TLS/容器/协议故障见部署设计 6.2。

### 7.3 网络变更后检查

按 6.3 执行网络验收，并确认 `signal.memorylong.com` 现有 Cloudflare/nginx 入口未受影响。
