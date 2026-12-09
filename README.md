# pymtr

单文件、仅依赖 Python 标准库实现的 **mtr（My Traceroute）**。

mtr = traceroute + ping：每一轮对每个 TTL 发送探测包，记录每一跳由哪台路由器应答，并持续统计该跳的丢包率与时延（Last / Avg / Best / Wrst / StDev）。

- 单个脚本 `pymtr.py`，无第三方依赖
- 兼容 **Python 2.7.5+** 与 **Python 3.x**
- 仅支持 IPv4

## 运行要求

pymtr 需要一个能收发 ICMP 报文的套接字，有两种方式：

- **有 root / 管理员权限**：使用原始套接字（raw socket），最可靠；
- **没有权限**：自动回退到非特权 ICMP 套接字（`SOCK_DGRAM` + `IPPROTO_ICMP`），
  macOS 原生支持，Linux 需要 `net.ipv4.ping_group_range` 覆盖当前用户。
  回退时会在 stderr 打印一行提示，探测、统计、报告都照常工作，**不需要 `sudo`**。

```bash
sudo python3 pymtr.py example.com     # Python 3.x + raw socket
sudo python2 pymtr.py example.com     # Python 2.7.5+ + raw socket
python3 pymtr.py -r -c 5 1.1.1.1      # 无需 root：自动使用非特权 ICMP 套接字
```

脚本的 shebang 是 `#!/usr/bin/env python`，只有当 `PATH` 里的 `python` 指向 2.7.5+ / 3.x 时才能直接 `./pymtr.py`；
现代系统通常只有 `python3`，所以建议显式写解释器。

Linux 上如果不想用完整 root，也可以只给解释器授权：

```bash
sudo setcap cap_net_raw+ep "$(readlink -f "$(command -v python3)")"
```

两种套接字都拿不到时，脚本会给出明确提示并以退出码 1 结束。

兼容性说明：脚本在 **Python 2.7.18** 与 **Python 3.15** 上实测通过；代码只使用 2.7.5 就已存在的语法和标准库接口
（`shutil.get_terminal_size` 这类只有 3.x 才有的接口放在 `try/except ImportError` 里），因此 2.7.5 及以上版本均可运行。

## 快速开始

```bash
# 交互式（实时刷新），按 q 退出
sudo python3 pymtr.py 8.8.8.8

# 报告模式：跑 10 轮后输出一张表并退出
sudo python3 pymtr.py -r 8.8.8.8

# 20 轮、不做反向 DNS
sudo python3 pymtr.py -r -c 20 -n 8.8.8.8

# UDP 探测（默认是 ICMP echo）
sudo python3 pymtr.py -u 1.1.1.1

# JSON 输出，便于脚本处理
sudo python3 pymtr.py --json -c 5 example.com

# 没有 root 也能跑（macOS / Linux ping_group_range）
python3 pymtr.py -r -c 5 1.1.1.1
```

输出示例：

```
Start: 2026-12-09T12:00:00+0800
HOST: example.com (93.184.216.34)
     Host                                Loss%   Snt    Last     Avg    Best    Wrst  StDev
  1. 192.168.1.1                           0.0%    10     1.2     1.5     0.9     2.4    0.4
  2. 10.20.0.1                             0.0%    10     5.1     6.3     4.8    12.7    2.1
  3. ???                                 100.0%    10     0.0     0.0     0.0     0.0    0.0
  4. example.com                           0.0%    10    20.4    21.0    19.8    24.9    1.3
```

- `???` 表示该 TTL 没有任何应答（路由器禁 ping 或丢包）
- `Loss%` 丢包率，`Snt` 已发送探测数，其余为 RTT（毫秒）
- `StDev` 为该跳所有样本的总体标准差

## 命令行参数

| 参数 | 说明 | 默认 |
| --- | --- | --- |
| `host` | 目标主机名或 IPv4 地址 | 必填 |
| `-r, --report` | 报告模式：跑完 `--cycles` 轮后输出一张表并退出 | 交互模式 |
| `-c, --cycles N` | 探测轮数 | 报告模式 10，交互模式不限 |
| `-i, --interval SEC` | 两轮之间的间隔（秒） | 1.0 |
| `-w, --timeout SEC` | 每轮等待应答的时间（秒） | 1.0 |
| `-m, --max-ttl N` | 最大 TTL（最大跳数） | 30 |
| `-f, --first-ttl N` | 第一个探测包的 TTL | 1 |
| `-s, --psize BYTES` | 包大小（含 IP 头） | 64 |
| `-u, --udp` | 使用 UDP 探测代替 ICMP echo | ICMP |
| `-n, --no-dns` | 不做反向 DNS，只显示 IP | 关闭 |
| `-b, --show-ips` | 同时显示主机名和 IP | 关闭 |
| `--json` | 以 JSON 输出结果（等同报告模式） | 关闭 |
| `-q, --quiet` | 不打印发送失败的告警 | 关闭 |
| `-V, --version` | 显示版本 | |

## 交互模式按键

| 按键 | 作用 |
| --- | --- |
| `q` | 退出，并输出最终统计表 |
| `r` | 清空统计重新开始 |
| `n` | 切换反向 DNS 开关 |

`Ctrl-C` 同样会退出并输出当前统计（退出码 130）。

当标准输出不是终端（例如重定向到文件）时，会自动切换为报告模式。

## 工作原理

1. 每个周期对 `first-ttl .. max-ttl` 各发送一个探测包，通过 `IP_TTL` 控制跳数；
   一旦目标主机在某个 TTL 被命中，后续周期只探测到该 TTL 为止。
   相邻探测之间留 2ms 间隔：macOS 会把 ICMP 发送排队、并在出队时才构造 IP 头，
   紧挨着连发会让所有探测都带上最后一次设置的 TTL（实测十连发全部按最后一个 TTL 发出）。
2. 用一个 `SOCK_RAW / IPPROTO_ICMP` 套接字接收所有 ICMP 报文：
   - `echo reply`（类型 0）说明到达目标；
   - `time exceeded`（类型 11）说明被中间路由器拦截，源地址即该跳路由器；
   - `destination unreachable`（类型 3）在 UDP 模式下表示到达目标（端口不可达）。
3. 对 `time exceeded` / `unreachable` 报文，解析其内部引用的原始 IP 头与前 8 字节，
   用 ICMP id/seq（UDP 模式用源端口 + 目的端口）匹配回对应的探测包，从而得到准确的 RTT。
4. 反向 DNS 放在后台线程里做，不阻塞探测。
5. 统计量按 mtr 的方式增量维护（计数、和、平方和、最好/最差值），内存占用与探测次数无关。

## 限制

- 仅 IPv4，不支持 IPv6（ICMPv6 报文格式不同）
- 不支持 TCP 探测模式（`-T`）
- 统计口径：丢包率 = (已发送 - 已应答) / 已发送，`StDev` 为总体标准差
- 非特权 ICMP 套接字并非所有系统都提供：拿不到时必须用 `sudo`；
  个别系统不会把 `time exceeded` 交给非特权套接字，此时中间跳会显示 `???`
- 非特权套接字路径已在 macOS 上联网实测（13 跳真实路由、ICMP 与 UDP 两种模式）；
  Linux 上依赖 `net.ipv4.ping_group_range`，本仓库的验证环境里没有 Linux，未实测

## 退出码

| 退出码 | 含义 |
| --- | --- |
| 0 | 正常结束 |
| 1 | 无法解析主机、没有 raw socket 权限等运行时错误 |
| 2 | 命令行参数非法（由 argparse 校验并打印用法） |
| 130 | 被 `Ctrl-C` 中断 |

## License

MIT
