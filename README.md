# 美国入口 + 法兰克福出口的双节点订阅

个人部署：Shadowrocket / Clash / Mihomo 的每份设备订阅都包含两个节点，两个节点连接的都是美国搬瓦工。

```text
US Direct - <device>             设备 → bwg → 目标
EU Frankfurt via US - <device>   设备 → bwg → hosteons → 目标
```

欧洲使用独立的设备身份，搬瓦工按认证身份固定选择出口。没有域名分类、GeoIP 选欧洲、测速选路或失败回退；欧洲不可达时，该节点连接失败。未知身份默认阻断。原美国身份、Reality 参数、设备订阅 URL 和历史流量继续保留。

## 日常使用

1. 在 Shadowrocket 更新原有订阅。每个设备的同一订阅会出现美国、欧洲两个节点。
2. 日常选择美国节点，使用自己的国内直连／其余代理规则。
3. 使用欧洲服务时，选择欧洲节点，并将 Shadowrocket 的全局路由切换为代理。
4. 节点订阅不包含 Shadowrocket 的全局路由开关；只换节点不会关闭国内直连规则。

一份订阅仅含当前设备的两个身份。请不要在设备间共用订阅，否则流量归属会合并。

全局模式仅保护由客户端接管的连接。关闭客户端、隧道崩溃或切回日常模式后的后台请求需要另外考虑；服务器不能阻断没有进入隧道的本地直连。节点支持 UDP 转发，但 Vision 的 UDP/443 行为及客户端是否回落 TCP 要以实际版本为准。

## 部署

本机需要 Python 3、SSH、SCP；两台机器需要 Debian/Ubuntu、root SSH 别名和相同 CPU 架构。主服务器需要已有本仓库的按设备 Xray、Nginx 和流量统计部署。欧洲端可以是空机器；若已有不受本工具管理的 Xray 配置，会停止以避免覆盖。

```bash
cp config.yaml.example config.yaml
# 填写现有设备名；默认 SSH 别名为 bwg 和 hosteons
chmod 600 config.yaml
./deploy.sh --dry-run
./deploy.sh
python3 verify.py --fault-test
```

`--dry-run` 只读。正式部署先备份两端，再从主服务器复制并校验同版本 Xray 二进制。不会自动升级主服务器内核。欧洲监听端口仅允许主服务器 IPv4，IPv6 入站也会阻断；该规则通过 systemd 在 Xray 启动前加载。

欧洲身份和密钥保存在远端 `/var/lib/xray/dual-exit.json`；重复执行复用身份。美国侧增加每设备 `+eu@vps` 身份，欧洲中转的服务间凭据不会出现在设备订阅中。配置先通过 Xray 校验，写入后检查 Nginx 和服务，失败会恢复本次修改前文件。

重复部署不会重新生成已有凭据，文件未变化时不重启 Xray。服务重新启动也继续使用固定出口，不以可用性改变路线。

全新主服务器可先使用保留的 `bootstrap.sh`（原单机部署入口）：

```bash
./bootstrap.sh --dry-run
./bootstrap.sh
./deploy.sh
```

`bootstrap.sh --force` 会重建凭据，仅用于明确的重装。正常升级使用 `deploy.sh`，它没有 `--force` 覆盖选项。双节点部署仅支持 SSH 别名；用户、端口和密钥在 `~/.ssh/config` 配置。

## 订阅格式

`output/subscription.txt` 保存各设备的统一订阅 URL，不在终端输出凭据。

- 原 URL：按 User-Agent 为 Shadowrocket 返回 Base64 VLESS URI 列表；其他客户端返回兼容 YAML 的 JSON 配置。
- 原 URL 后追加 `/shadowrocket`：强制返回 Shadowrocket 格式。
- 原 URL 后追加 `/clash`：强制返回 Clash/Mihomo 格式。
- 也支持 `?format=shadowrocket` / `?format=clash`。

这两种格式都只有美国和欧洲两个节点，且连接地址都是搬瓦工。Clash/Mihomo 配置中的 Proxy 是手动选择组，不包含 DIRECT 或自动回退。其日常规则为国内 IP 直连、其余 Proxy；全局使用时将 Proxy 组选择欧洲，再将 Global 选择欧洲（或选择已指向欧洲的 Proxy 组），这样配置中显式经 Proxy 转发的 DNS 也使用欧洲通道。

沿用现有的 HTTP 订阅端口和 URL，因此此变更没有为订阅传输添加 TLS；Reality 代理流量本身是加密的。订阅包含认证信息，只保存在忽略的 `output/` 和远端受控路径中，不要提交或公开这些文件。

## 验证

```bash
python3 -m unittest -v test_dual_exit.py
python3 verify.py
python3 verify.py --fault-test
# 如未安装 Clash Verge，可提供自己的 mihomo 二进制
python3 verify.py --client /absolute/path/to/mihomo --fault-test
```

验证器启动独立临时客户端，使用随机 localhost 端口，不更改现有 Clash Verge / Shadowrocket 的运行配置。验证内容：

- 所有订阅两种格式均可获取且恰好两个节点，没有其他设备凭据；无效 token 返回 404。
- 已发布的 Mihomo 配置通过真实客户端语法检查。
- 每个身份经真实 HTTPS 请求返回预期的美国或德国出口 IP，且各自统计计数增长。
- 两条路径经 SOCKS UDP 发出的 DNS 源地址回显符合预期出口。
- `--fault-test` 临时阻断搬瓦工到欧洲的唯一中转连接：欧洲 TCP/UDP 失败，美国仍能访问；解除后欧洲恢复。
- 注入故障前先安排 60 秒自动撤销，并在正常或异常退出时主动撤销。

验证不登录银行、交易所，不进行 HTTPS 解密，也不代表已经在每个实际 App 或 Shadowrocket UI 上测试过。客户端断开后的系统行为需要设备侧验收。

完整结果位于本次 `output/deploy-*/verify-*/report.json`，包含实际 IP 等私有部署数据；不要公开。`output/dual-exit-latest` 指向最近部署目录。

## 流量统计与回滚

```bash
ssh bwg /usr/local/bin/vless-traffic show
ssh bwg /usr/local/bin/vless-traffic show --by-route
ssh bwg /usr/local/bin/vless-traffic show --json
ssh bwg /usr/local/bin/vless-traffic export > traffic.csv
```

默认按设备合并美国和欧洲流量，`--by-route` 显示原身份与 `+eu@vps` 身份。旧历史数据保留；每分钟采样和正常停机前采样继续工作，计数器不被重置。突然断电仍可能丢失上一次采样后的增量。

每次部署的私有目录包含两端备份和部署清单。远端变更前的逐文件状态保存在 `/root/vless-backups/dual-*/rollback.json`。部署期间校验失败会自动恢复当前主机；跨主机不是分布式事务，若欧洲成功而主机失败，旧美国服务仍保留，欧洲新增服务可供重试。手动回滚需使用对应主机的记录调用 `remote_manage.restore`，并先确认要撤销的是哪一轮部署，不要回滚其他工作。

## 文件

| 文件 | 用途 |
|---|---|
| `deploy.sh` / `deploy.py` | 双服务器预检、备份和幂等部署 |
| `dual_exit.py` | 固定出口路由及两种订阅生成 |
| `remote_manage.py` | 远端配置测试、原子文件替换和回滚 |
| `verify.py` | 实际出口、UDP、统计和故障测试 |
| `traffic_stats.py` | 持久化设备及出口流量 |
| `bootstrap.sh` / `install_vless.sh` | 保留的全新主服务器安装流程 |
| `read_config.py` | 无第三方依赖的配置读取器 |
| `test_dual_exit.py` | 身份保留、拒绝默认路由和统计回归测试 |

MIT。
