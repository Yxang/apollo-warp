# ApolloWarp

ApolloWarp 将 [Apollo](https://github.com/ClassicOldSong/Apollo) 或 [Sunshine](https://github.com/LizardByte/Sunshine) 被控端与 [Moonlight Qt](https://github.com/moonlight-stream/moonlight-qt) 客户端连在一起。三端悬浮菜单可连接主机、切换分辨率和防窥模式、同步剪贴板。客户端会在 LAN 和 ZeroTier 地址之间按延迟选路。

## 安装

需要 Python 3.9+ 与 Moonlight Qt。发布包在 [GitHub Releases](https://github.com/yxang/apollo-warp/releases)。

| 平台 | 安装与启动 |
| --- | --- |
| macOS | 解压后打开 `ApolloWarp.app`。从源码安装可运行 `bash scripts/install-mac-client.sh`。 |
| Windows | 在解压目录运行 `powershell -ExecutionPolicy Bypass -File scripts/install-windows.ps1 -Mode Client`，从开始菜单打开 ApolloWarp。安装被控端时以管理员身份执行，选择 `-Mode Host` 或 `-Mode Both`。 |
| Linux | 解压后运行 `bash scripts/install-linux.sh --client`，再从应用菜单打开 ApolloWarp Overlay。无头被控端可运行 `bash scripts/install-linux.sh --host-headless`。 |

macOS 发布包内置 CLI，可运行 `ApolloWarp.app/Contents/Resources/bin/apollo-warp`。Windows 从解压目录运行 `py -3 apollo_warp/cli.py`。Linux 安装器把 CLI 链接到 `~/.local/bin/apollo-warp`。

## 配置被控端与客户端

在已有 Apollo 或 Sunshine 的机器上手动配置时，先运行 `apollo-warp provision-host <Apollo 配置目录>`，再运行 `apollo-warp serve-agent`。安装器会为其管理的被控端完成这两步。首次配置或启动时，程序会自动生成共享密钥并保存到 `agent.json`。要让多台被控端共享一套客户端配置，用 `APOLLO_WARP_TOKEN` 将同一个密钥提供给各被控端，配置后重启相关 agent。

在被控端运行 `apollo-warp export-enroll`。将输出的 `warp://` 配网串复制给客户端。纯密钥可用 `apollo-warp export-token` 导出，也可交给 `enroll`。配网串包含共享密钥，请像密码一样保存和传递。

```sh
apollo-warp enroll '<配网串或密钥>'
apollo-warp discover --save
apollo-warp hosts
apollo-warp --target '<发现的主机名>' connect --preset 2560x1440@120
```

悬浮菜单的 **Discover Hosts** 会刷新主机列表。发现会同时广播签名 UDP 请求，并通过 HTTP 探测本机 IPv4 网段和已知邻居。可重复传入 `--subnet 10.20.30.0/24` 追加跨网段或 ZeroTier 网段，也可在 `client.json` 的 `scan_subnets` 中保存网段。每个扫描网段支持最多 256 个地址。发现的在线主机会更新到 `hosts.json`，原有的离线条目会保留。

状态文件位于 `~/.config/apollo-warp`，Windows 使用 `%LOCALAPPDATA%\ApolloWarp`。可通过 `APOLLO_WARP_STATE_DIR` 或 CLI 全局选项 `--state-dir` 指定目录。`agent.json` 支持用 `name`、`lan`、`zerotier` 和 `gpu` 覆盖自动识别结果。Web HUD 在被控端的 `http://<主机地址>:28495/hud`，页面提示输入共享密钥。

Agent 在 TCP 和 UDP 上都使用端口 `28495`。TCP 控制请求通过 `X-Warp-Token` 鉴权，UDP 通过 HMAC 校验。HTTP 控制面应运行在受信任的 LAN 或加密的 ZeroTier 网络内，因为 HTTP 请求本身以明文传输。

## 测试

```sh
PYTHONPATH="$PWD" python3 -m unittest discover -s tests -p 'test_*.py' -v
```
