# pymtr

A single-file **mtr (My Traceroute)** built on the Python standard library only.

mtr = traceroute + ping: every cycle sends one probe per TTL, records which router answers at each hop, and keeps per-hop loss and latency statistics (Last / Avg / Best / Wrst / StDev).

- One script, `pymtr.py`, no third-party dependencies
- Compatible with **Python 2.7.5+** and **Python 3.x**
- IPv4 only

## Requirements

pymtr needs a socket that can send and receive ICMP packets. There are two ways to get one:

- **root / administrator**: a raw socket, the most reliable option;
- **no privileges**: it automatically falls back to an unprivileged ICMP socket (`SOCK_DGRAM` + `IPPROTO_ICMP`).
  macOS supports this natively; Linux needs `net.ipv4.ping_group_range` to cover the current user.
  On fallback a one-line notice goes to stderr and probing, statistics and reporting all work as usual, so **no `sudo` is required**.

```bash
sudo python3 pymtr.py example.com     # Python 3.x + raw socket
sudo python2 pymtr.py example.com     # Python 2.7.5+ + raw socket
python3 pymtr.py -r -c 5 1.1.1.1      # no root: unprivileged ICMP socket
```

The shebang is `#!/usr/bin/env python`, so `./pymtr.py` only works when `python` on `PATH` points at 2.7.5+ / 3.x.
Modern systems usually ship only `python3`, so name the interpreter explicitly.

On Linux you can grant the interpreter the capability instead of using full root:

```bash
sudo setcap cap_net_raw+ep "$(readlink -f "$(command -v python3)")"
```

When neither socket can be obtained, the script explains why and exits with code 1.

Compatibility note: the script was tested on **Python 2.7.18** and **Python 3.15**. It only uses syntax and standard-library APIs that already existed in 2.7.5
(interfaces that exist only in 3.x, such as `shutil.get_terminal_size`, live inside `try/except ImportError`), so every version from 2.7.5 up works.

## Quick start

```bash
# interactive (live refresh), press q to quit
sudo python3 pymtr.py 8.8.8.8

# report mode: run 10 cycles, print one table and exit
sudo python3 pymtr.py -r 8.8.8.8

# 20 cycles, no reverse DNS
sudo python3 pymtr.py -r -c 20 -n 8.8.8.8

# UDP probes (ICMP echo is the default)
sudo python3 pymtr.py -u 1.1.1.1

# JSON output, for scripting
sudo python3 pymtr.py --json -c 5 example.com

# works without root (macOS / Linux ping_group_range)
python3 pymtr.py -r -c 5 1.1.1.1
```

Sample output:

```
Start: 2026-12-09T12:00:00+0800
HOST: example.com (93.184.216.34)
     Host                                Loss%   Snt    Last     Avg    Best    Wrst  StDev
  1. 192.168.1.1                           0.0%    10     1.2     1.5     0.9     2.4    0.4
  2. 10.20.0.1                             0.0%    10     5.1     6.3     4.8    12.7    2.1
  3. ???                                 100.0%    10     0.0     0.0     0.0     0.0    0.0
  4. example.com                           0.0%    10    20.4    21.0    19.8    24.9    1.3
```

- `???` means that TTL got no reply at all (the router blocks ping or drops the probe)
- `Loss%` is the loss rate, `Snt` the number of probes sent, the remaining columns are RTTs in milliseconds
- `StDev` is the population standard deviation of all samples for that hop

## Command-line options

| Option | Description | Default |
| --- | --- | --- |
| `host` | target hostname or IPv4 address | required |
| `-r, --report` | report mode: run `--cycles` cycles, print one table and exit | interactive mode |
| `-c, --cycles N` | number of probe cycles | 10 in report mode, unlimited in interactive mode |
| `-i, --interval SEC` | pause between cycles (seconds) | 1.0 |
| `-w, --timeout SEC` | how long each cycle waits for replies (seconds) | 1.0 |
| `-m, --max-ttl N` | maximum TTL (maximum hop count) | 30 |
| `-f, --first-ttl N` | TTL of the first probe | 1 |
| `-s, --psize BYTES` | packet size (including the IP header) | 64 |
| `-u, --udp` | probe with UDP instead of ICMP echo | ICMP |
| `-n, --no-dns` | skip reverse DNS, show IPs only | off |
| `-b, --show-ips` | show hostname and IP together | off |
| `--json` | print the result as JSON (implies report mode) | off |
| `-q, --quiet` | do not warn about failed sends | off |
| `-V, --version` | print the version | |

## Interactive mode keys

| Key | Action |
| --- | --- |
| `q` | quit and print the final statistics table |
| `r` | clear the statistics and start over |
| `n` | toggle reverse DNS |

`Ctrl-C` also quits and prints the current statistics (exit code 130).

When standard output is not a terminal (for example when redirected to a file), pymtr switches to report mode automatically.

## How it works

1. Every cycle sends one probe for each TTL in `first-ttl .. max-ttl`, using `IP_TTL` to control the hop count;
   once the target answers at some TTL, later cycles only probe up to that TTL.
   Adjacent probes are spaced 2 ms apart: macOS queues ICMP sends and only builds the IP header when the packet leaves the queue,
   so back-to-back sends would all carry the last TTL that was set (ten probes in a row were observed to go out with the final TTL).
2. One `SOCK_RAW / IPPROTO_ICMP` socket receives every ICMP packet:
   - `echo reply` (type 0) means the target was reached;
   - `time exceeded` (type 11) means an intermediate router dropped the probe, and its source address is that hop's router;
   - `destination unreachable` (type 3) in UDP mode means the target was reached (port unreachable).
3. For `time exceeded` / `unreachable` packets, the quoted original IP header and its first 8 bytes are parsed,
   and the ICMP id/seq (source port + destination port in UDP mode) is matched back to the probe, which yields an accurate RTT.
4. Reverse DNS runs in a background thread so it never blocks probing.
5. Statistics are maintained incrementally the way mtr does (count, sum, sum of squares, best, worst), so memory use does not grow with the number of probes.

## Limitations

- IPv4 only, no IPv6 (ICMPv6 packets have a different layout)
- No TCP probe mode (`-T`)
- Accounting: loss rate = (sent - answered) / sent, and `StDev` is the population standard deviation
- Not every system offers an unprivileged ICMP socket: when it is unavailable you must use `sudo`;
  some systems do not hand `time exceeded` to unprivileged sockets, in which case intermediate hops show `???`
- The unprivileged path was tested on a live network on macOS (a real 13-hop route, in both ICMP and UDP mode);
  on Linux it depends on `net.ipv4.ping_group_range`, and this repository's verification environment had no Linux, so it is untested there

## Exit codes

| Exit code | Meaning |
| --- | --- |
| 0 | finished normally |
| 1 | runtime error such as an unresolvable host or no raw socket permission |
| 2 | invalid command line (argparse prints the usage) |
| 130 | interrupted with `Ctrl-C` |

## License

MIT
