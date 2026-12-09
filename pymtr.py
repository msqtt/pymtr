#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""pymtr - "My Traceroute" in a single Python file, standard library only.

Runs on Python 2.7.5+ and Python 3.x. IPv4 only.

pymtr combines traceroute and ping: every cycle it sends one probe per TTL,
learns which router answered for each hop and keeps ping statistics (loss,
last/avg/best/worst RTT and standard deviation) for every hop.

Raw sockets are required to craft ICMP probes and to receive the ICMP
"time exceeded" replies, so the most reliable way to run pymtr is with
elevated privileges:

    sudo python3 pymtr.py example.com
    # Linux, without full root:
    sudo setcap cap_net_raw+ep "$(readlink -f "$(command -v python3)")"

Without those privileges pymtr falls back to an unprivileged ICMP socket,
which macOS provides and Linux provides when net.ipv4.ping_group_range
covers the user. The trace still works there, without root.
"""

from __future__ import print_function

import argparse
import errno
import json
import math
import os
import select
import socket
import struct
import sys
import threading
import time

try:
    import queue
except ImportError:  # Python 2
    import Queue as queue

try:
    import termios
    import tty
except ImportError:  # Windows
    termios = None
    tty = None

try:
    from shutil import get_terminal_size
except ImportError:  # Python 2
    get_terminal_size = None

VERSION = '1.0.0'

ICMP_ECHO_REPLY = 0
ICMP_DEST_UNREACH = 3
ICMP_ECHO_REQUEST = 8
ICMP_TIME_EXCEEDED = 11

IPPROTO_ICMP = socket.IPPROTO_ICMP
IPPROTO_UDP = socket.IPPROTO_UDP
IP_TTL = getattr(socket, 'IP_TTL', 2)

# UDP probes use destination port UDP_BASE_PORT + sequence number, which
# keeps the port inside the valid range as long as seq < UDP_SEQ_LIMIT.
UDP_BASE_PORT = 33434
UDP_SEQ_LIMIT = 32000

IP_HEADER_LEN = 20
ICMP_HEADER_LEN = 8
MIN_PSIZE = IP_HEADER_LEN + ICMP_HEADER_LEN

# macOS queues ICMP sends and builds the IP header when the packet leaves the
# queue, so a TTL set right after the previous sendto() can end up on the
# wrong probe: measured on an unprivileged ICMP socket, a tight loop of ten
# probes all went out with the last TTL set. Spacing the probes of one cycle
# keeps every probe on its own TTL.
PROBE_GAP = 0.002


class FatalError(Exception):
    """Raised for errors that should end the program with a message."""


def checksum(data):
    """RFC 1071 internet checksum, works on both str (py2) and bytes (py3)."""
    if len(data) % 2:
        data = data + b'\x00'
    words = struct.unpack('!%dH' % (len(data) // 2), data)
    total = sum(words)
    while total >> 16:
        total = (total & 0xffff) + (total >> 16)
    return ~total & 0xffff


def build_icmp_echo(ident, seq, payload):
    """Build an ICMP echo request packet (type 8, code 0)."""
    header = struct.pack('!BBHHH', ICMP_ECHO_REQUEST, 0, 0, ident, seq)
    chk = checksum(header + payload)
    return struct.pack('!BBHHH', ICMP_ECHO_REQUEST, 0, chk, ident, seq) + payload


def parse_packet(data):
    """Split a packet read from a raw ICMP socket.

    Returns (src_ip, icmp_type, icmp_code, icmp_header_and_body, inner_proto,
    inner_l4, inner_dst) or None when the packet is too short to be useful.
    ``inner_*`` describe the packet quoted inside an ICMP error message.
    """
    if len(data) < IP_HEADER_LEN + ICMP_HEADER_LEN:
        return None
    ihl = (struct.unpack('!B', data[0:1])[0] & 0x0f) * 4
    if ihl < IP_HEADER_LEN or len(data) < ihl + ICMP_HEADER_LEN:
        return None
    src = socket.inet_ntoa(data[12:16])
    icmp = data[ihl:]
    icmp_type, icmp_code = struct.unpack('!BB', icmp[:2])

    inner_proto = None
    inner_l4 = b''
    inner_dst = None
    if icmp_type in (ICMP_DEST_UNREACH, ICMP_TIME_EXCEEDED):
        quoted = icmp[ICMP_HEADER_LEN:]
        if len(quoted) >= IP_HEADER_LEN:
            inner_ihl = (struct.unpack('!B', quoted[0:1])[0] & 0x0f) * 4
            if inner_ihl >= IP_HEADER_LEN and len(quoted) >= inner_ihl:
                inner_proto = struct.unpack('!B', quoted[9:10])[0]
                inner_dst = socket.inet_ntoa(quoted[16:20])
                inner_l4 = quoted[inner_ihl:]
    return src, icmp_type, icmp_code, icmp, inner_proto, inner_l4, inner_dst


def term_size():
    """Return (columns, lines) of the terminal."""
    if get_terminal_size is not None:
        try:
            size = get_terminal_size()
            return size.columns or 80, size.lines or 24
        except Exception:
            pass
    try:
        import fcntl
        packed = fcntl.ioctl(sys.stdout.fileno(), termios.TIOCGWINSZ, b'\x00' * 8)
        rows, cols = struct.unpack('HHHH', packed)[:2]
        return cols or 80, rows or 24
    except Exception:
        return 80, 24


def stamp(when):
    return time.strftime('%Y-%m-%dT%H:%M:%S%z', time.localtime(when))


class HostStat(object):
    """Ping statistics of one responding address."""

    __slots__ = ('ip', 'received', 'last', 'best', 'worst', 'total', 'total_sq')

    def __init__(self, ip):
        self.ip = ip
        self.received = 0
        self.last = 0.0
        self.best = 0.0
        self.worst = 0.0
        self.total = 0.0
        self.total_sq = 0.0

    def add(self, rtt):
        if self.received == 0 or rtt < self.best:
            self.best = rtt
        if self.received == 0 or rtt > self.worst:
            self.worst = rtt
        self.received += 1
        self.last = rtt
        self.total += rtt
        self.total_sq += rtt * rtt

    def avg(self):
        if not self.received:
            return 0.0
        return self.total / self.received

    def stdev(self):
        if self.received < 2:
            return 0.0
        variance = self.total_sq / self.received - self.avg() ** 2
        if variance <= 0:
            return 0.0
        return math.sqrt(variance)

    def loss(self, sent):
        if not sent:
            return 0.0
        return (sent - self.received) * 100.0 / sent


class Hop(object):
    """One TTL: how many probes were sent and who answered them."""

    def __init__(self, ttl):
        self.ttl = ttl
        self.sent = 0
        self.hosts = []
        self.index = {}

    def add_reply(self, ip, rtt):
        stat = self.index.get(ip)
        if stat is None:
            stat = HostStat(ip)
            self.index[ip] = stat
            self.hosts.append(stat)
        stat.add(rtt)


class Resolver(threading.Thread):
    """Reverse DNS lookups in the background so probing never blocks."""

    def __init__(self):
        threading.Thread.__init__(self)
        self.daemon = True
        self.queue = queue.Queue()
        self.names = {}
        self.submitted = set()

    def submit(self, ip):
        if ip in self.submitted:
            return
        self.submitted.add(ip)
        self.queue.put(ip)

    def run(self):
        while True:
            ip = self.queue.get()
            if ip is None:
                break
            try:
                name = socket.gethostbyaddr(ip)[0]
            except (socket.error, socket.herror, socket.gaierror):
                name = ip
            self.names[ip] = name

    def name(self, ip):
        return self.names.get(ip, ip)

    def flush(self, timeout):
        if self.ident is None:
            return
        self.queue.put(None)
        self.join(timeout)


class RawTerminal(object):
    """cbreak mode on stdin so single key presses can be polled."""

    def __init__(self, fd):
        self.fd = fd
        self.saved = None

    def enter(self):
        try:
            self.saved = termios.tcgetattr(self.fd)
            tty.setcbreak(self.fd)
        except (termios.error, AttributeError):
            self.saved = None

    def restore(self):
        if self.saved is not None:
            try:
                termios.tcsetattr(self.fd, termios.TCSADRAIN, self.saved)
            except termios.error:
                pass
            self.saved = None


class Mtr(object):
    def __init__(self, opt):
        self.opt = opt
        self.host = opt.host
        self.target_ip = self.resolve(opt.host)
        self.mode = 'udp' if opt.udp else 'icmp'
        self.first_ttl = opt.first_ttl
        self.max_ttl = opt.max_ttl
        self.interval = opt.interval
        self.timeout = opt.timeout
        self.psize = opt.psize
        self.max_cycles = opt.cycles
        self.dns = not opt.no_dns
        self.show_ips = opt.show_ips
        self.json_output = opt.json
        self.live = not opt.report and not opt.json
        self.keys = self.live and termios is not None and sys.stdin.isatty()

        self.ident = os.getpid() & 0xffff
        self.seq = 0
        self.seq_limit = UDP_SEQ_LIMIT if self.mode == 'udp' else 0xffff
        self.hops = {}
        self.outstanding = {}
        self.path_end = None
        self.cycles_done = 0
        self.stop = False
        self.first_draw = True
        self.start_time = time.time()
        self.resolver = Resolver()
        self.recv_sock = None
        self.send_sock = None
        self.udp_port = 0
        self.unprivileged = False

    @staticmethod
    def resolve(host):
        try:
            infos = socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise FatalError('cannot resolve %s: %s' % (host, exc))
        if not infos:
            raise FatalError('cannot resolve %s: no IPv4 address' % host)
        return infos[0][4][0]

    def open_sockets(self):
        try:
            self.recv_sock = socket.socket(socket.AF_INET, socket.SOCK_RAW, IPPROTO_ICMP)
        except socket.error as exc:
            if exc.errno in (errno.EPERM, errno.EACCES):
                self.recv_sock = self.open_unprivileged()
            else:
                raise FatalError('cannot create a raw ICMP socket: %s' % exc)
        try:
            self.recv_sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
        except socket.error:
            pass
        if self.mode == 'udp':
            self.send_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, IPPROTO_UDP)
            self.send_sock.bind(('', 0))
            self.udp_port = self.send_sock.getsockname()[1]
        else:
            self.send_sock = self.recv_sock

    def open_unprivileged(self):
        """Fall back to an ICMP socket that needs no privileges.

        macOS, and Linux with net.ipv4.ping_group_range covering the user,
        let ordinary processes open SOCK_DGRAM/IPPROTO_ICMP sockets. The
        kernel builds the IP header and still hands us the "time exceeded"
        and "unreachable" errors that quote our probes, so probing works
        without root. Linux rewrites the ICMP id to the socket's local port,
        so the id is read back from the socket instead of being guessed.
        """
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, IPPROTO_ICMP)
        except socket.error:
            raise FatalError(
                'cannot create an ICMP socket (permission denied).\n'
                'pymtr needs root/administrator privileges to send ICMP probes and\n'
                'to receive ICMP "time exceeded" replies, for example:\n'
                '    sudo %s %s' % (sys.executable, ' '.join(sys.argv)))
        try:
            sock.bind(('', 0))
        except socket.error:
            pass
        try:
            port = sock.getsockname()[1]
        except socket.error:
            port = 0
        if port:
            self.ident = port & 0xffff
        self.unprivileged = True
        sys.stderr.write('pymtr: raw ICMP socket denied, using an unprivileged '
                         'ICMP socket; hops that never answer show ???\n')
        return sock

    def close_sockets(self):
        for sock in (self.recv_sock, self.send_sock):
            if sock is not None:
                try:
                    sock.close()
                except socket.error:
                    pass

    def payload(self):
        return b'\x00' * max(0, self.psize - MIN_PSIZE)

    def send_probe(self, ttl):
        self.seq = (self.seq + 1) % self.seq_limit
        seq = self.seq
        try:
            self.send_sock.setsockopt(socket.IPPROTO_IP, IP_TTL, ttl)
            if self.mode == 'icmp':
                packet = build_icmp_echo(self.ident, seq, self.payload())
                self.send_sock.sendto(packet, (self.target_ip, 0))
            else:
                self.send_sock.sendto(self.payload(), (self.target_ip, UDP_BASE_PORT + seq))
        except socket.error as exc:
            # A UDP socket reports ICMP errors (e.g. ECONNREFUSED) on later
            # sends; the probe itself did leave the host, so it still counts.
            if exc.errno not in (errno.ECONNREFUSED, errno.EHOSTUNREACH,
                                 errno.ENETUNREACH, errno.EPERM, errno.EACCES):
                if not self.opt.quiet:
                    sys.stderr.write('pymtr: send failed: %s\n' % exc)
        hop = self.hops.get(ttl)
        if hop is None:
            hop = self.hops[ttl] = Hop(ttl)
        hop.sent += 1
        self.outstanding[seq] = (ttl, time.time())

    def send_cycle(self):
        last_ttl = self.path_end or self.max_ttl
        for ttl in range(self.first_ttl, last_ttl + 1):
            self.send_probe(ttl)
            if ttl != last_ttl:
                time.sleep(PROBE_GAP)

    def handle_packet(self, data, recv_time):
        parsed = parse_packet(data)
        if parsed is None:
            return
        src, icmp_type, icmp_code, icmp, inner_proto, inner_l4, inner_dst = parsed

        if icmp_type == ICMP_ECHO_REPLY:
            if self.mode != 'icmp':
                return
            ident, seq = struct.unpack('!HH', icmp[4:8])
            if ident != self.ident:
                return
        elif icmp_type in (ICMP_DEST_UNREACH, ICMP_TIME_EXCEEDED):
            if inner_dst != self.target_ip or not inner_l4:
                return
            if inner_proto == IPPROTO_ICMP:
                if self.mode != 'icmp' or len(inner_l4) < ICMP_HEADER_LEN:
                    return
                ident, seq = struct.unpack('!HH', inner_l4[4:8])
                if ident != self.ident:
                    return
            elif inner_proto == IPPROTO_UDP:
                if self.mode != 'udp' or len(inner_l4) < 4:
                    return
                sport, dport = struct.unpack('!HH', inner_l4[:4])
                if sport != self.udp_port:
                    return
                seq = dport - UDP_BASE_PORT
            else:
                return
        else:
            return

        entry = self.outstanding.pop(seq, None)
        if entry is None:
            return
        ttl, sent_at = entry
        rtt = max(0.0, (recv_time - sent_at) * 1000.0)

        hop = self.hops.get(ttl)
        if hop is None:
            hop = self.hops[ttl] = Hop(ttl)
        hop.add_reply(src, rtt)
        if self.dns:
            self.resolver.submit(src)

        reached = src == self.target_ip and icmp_type in (ICMP_ECHO_REPLY, ICMP_DEST_UNREACH)
        if reached and (self.path_end is None or ttl < self.path_end):
            self.path_end = ttl

    def prune(self):
        cutoff = time.time() - max(10.0, self.interval * 5)
        stale = [seq for seq, entry in self.outstanding.items() if entry[1] < cutoff]
        for seq in stale:
            del self.outstanding[seq]

    def handle_key(self):
        try:
            ch = os.read(sys.stdin.fileno(), 1)
        except (OSError, ValueError):
            return
        if isinstance(ch, bytes):
            ch = ch.decode('latin-1')
        ch = ch.lower()
        if ch == 'q':
            self.stop = True
        elif ch == 'r':
            self.hops = {}
            self.outstanding = {}
            self.path_end = None
            self.cycles_done = 0
            self.start_time = time.time()
        elif ch == 'n':
            self.dns = not self.dns
            if self.dns:
                for hop in self.hops.values():
                    for stat in hop.hosts:
                        self.resolver.submit(stat.ip)

    def poll_key(self, timeout):
        try:
            ready, _, _ = select.select([sys.stdin], [], [], timeout)
        except (select.error, OSError, ValueError):
            return
        if ready:
            self.handle_key()

    def collect(self, deadline):
        while self.outstanding and not self.stop:
            remaining = deadline - time.time()
            if remaining <= 0:
                break
            watch = [self.recv_sock]
            if self.keys:
                watch.append(sys.stdin)
                remaining = min(remaining, 0.2)
            try:
                ready, _, _ = select.select(watch, [], [], remaining)
            except (select.error, OSError, ValueError):
                break
            if self.recv_sock in ready:
                try:
                    data = self.recv_sock.recv(65535)
                except socket.error:
                    continue
                self.handle_packet(data, time.time())
            if self.keys and sys.stdin in ready:
                self.handle_key()

    def idle(self, until):
        while not self.stop:
            remaining = until - time.time()
            if remaining <= 0:
                break
            if self.keys:
                self.poll_key(min(remaining, 0.05))
            else:
                time.sleep(remaining)

    def run(self):
        self.open_sockets()
        self.resolver.start()
        try:
            while not self.stop:
                if self.max_cycles is not None and self.cycles_done >= self.max_cycles:
                    break
                self.prune()
                cycle_start = time.time()
                self.send_cycle()
                self.collect(time.time() + self.timeout)
                self.cycles_done += 1
                if self.live:
                    self.draw()
                self.idle(cycle_start + self.interval)
        finally:
            self.close_sockets()

    def host_label(self, ip):
        if not self.dns:
            return ip
        name = self.resolver.name(ip)
        if self.show_ips and name != ip:
            return '%s (%s)' % (name, ip)
        return name

    def host_width(self):
        cols = term_size()[0] if sys.stdout.isatty() else 100
        return max(16, min(40, cols - 57))

    def table_lines(self, width):
        lines = []
        last_ttl = self.path_end or self.max_ttl
        for ttl in range(self.first_ttl, last_ttl + 1):
            hop = self.hops.get(ttl)
            sent = hop.sent if hop else 0
            if hop is None or not hop.hosts:
                lines.append(self.row(ttl, '???', None, sent, width))
                continue
            for stat in hop.hosts:
                lines.append(self.row(ttl, self.host_label(stat.ip), stat, sent, width))
        return lines

    @staticmethod
    def row(ttl, label, stat, sent, width):
        if stat is None or not stat.received:
            loss, last, avg, best, worst, stdev = 100.0, 0.0, 0.0, 0.0, 0.0, 0.0
        else:
            loss = stat.loss(sent)
            last, avg = stat.last, stat.avg()
            best, worst, stdev = stat.best, stat.worst, stat.stdev()
        return '%3d. %-*s %5.1f%% %5d %7.1f %7.1f %7.1f %7.1f %6.1f' % (
            ttl, width, label[:width], loss, sent, last, avg, best, worst, stdev)

    @staticmethod
    def header(width):
        return '     %-*s %5s%% %5s %7s %7s %7s %7s %6s' % (
            width, 'Host', 'Loss', 'Snt', 'Last', 'Avg', 'Best', 'Wrst', 'StDev')

    def screen_lines(self):
        width = self.host_width()
        return [
            'pymtr %s  %s (%s)  %s  cycle %d' % (
                VERSION, self.host, self.target_ip, stamp(time.time()), self.cycles_done),
            'Keys: q quit | r reset statistics | n toggle DNS',
            self.header(width),
        ] + self.table_lines(width)

    def report_lines(self):
        width = self.host_width()
        return [
            'Start: %s' % stamp(self.start_time),
            'HOST: %s (%s)' % (self.host, self.target_ip),
            self.header(width),
        ] + self.table_lines(width)

    def draw(self):
        cols, rows = term_size()
        lines = [line[:cols - 1] for line in self.screen_lines()][:rows - 1]
        out = ['\x1b[2J\x1b[H' if self.first_draw else '\x1b[H']
        self.first_draw = False
        for line in lines:
            out.append('\x1b[2K' + line + '\n')
        out.append('\x1b[J')
        sys.stdout.write(''.join(out))
        sys.stdout.flush()

    def result(self):
        hops = []
        last_ttl = self.path_end or self.max_ttl
        for ttl in range(self.first_ttl, last_ttl + 1):
            hop = self.hops.get(ttl)
            sent = hop.sent if hop else 0
            hosts = []
            if hop is not None:
                for stat in hop.hosts:
                    hosts.append({
                        'ip': stat.ip,
                        'name': self.resolver.name(stat.ip) if self.dns else stat.ip,
                        'sent': sent,
                        'received': stat.received,
                        'loss': round(stat.loss(sent), 2),
                        'last': round(stat.last, 2),
                        'avg': round(stat.avg(), 2),
                        'best': round(stat.best, 2),
                        'worst': round(stat.worst, 2),
                        'stdev': round(stat.stdev(), 2),
                    })
            hops.append({'ttl': ttl, 'sent': sent, 'hosts': hosts})
        return {
            'version': VERSION,
            'host': self.host,
            'target': self.target_ip,
            'mode': self.mode,
            'start': stamp(self.start_time),
            'end': stamp(time.time()),
            'cycles': self.cycles_done,
            'hops': hops,
        }

    def finish(self):
        self.resolver.flush(2.0 if self.live else 5.0)
        if self.json_output:
            json.dump(self.result(), sys.stdout, indent=2)
            sys.stdout.write('\n')
        else:
            if self.live:
                sys.stdout.write('\n')
            sys.stdout.write('\n'.join(self.report_lines()) + '\n')
        sys.stdout.flush()


def build_parser():
    parser = argparse.ArgumentParser(
        prog='pymtr.py',
        description='My Traceroute: traceroute plus per-hop ping statistics '
                    '(standard library only).',
        epilog='examples:\n'
               '  sudo python3 pymtr.py example.com\n'
               '  sudo python3 pymtr.py -r -c 20 -n 8.8.8.8\n'
               '  sudo python3 pymtr.py -u -i 0.5 1.1.1.1\n'
               '  sudo python3 pymtr.py --json -c 5 example.com\n'
               '  python3 pymtr.py -r -c 5 1.1.1.1   # no root: unprivileged ICMP socket\n'
               'python2 works too (2.7.5+); the shebang expects "python" on PATH.\n',
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('host', help='target host name or IPv4 address')
    parser.add_argument('-r', '--report', action='store_true',
                        help='report mode: run --cycles cycles, print one table and exit')
    parser.add_argument('-c', '--cycles', type=int, default=None, metavar='N',
                        help='number of probe cycles (default: 10 in report mode, '
                             'unlimited in interactive mode)')
    parser.add_argument('-i', '--interval', type=float, default=1.0, metavar='SEC',
                        help='seconds between cycles (default: 1.0)')
    parser.add_argument('-w', '--timeout', type=float, default=1.0, metavar='SEC',
                        help='seconds to wait for the replies of one cycle (default: 1.0)')
    parser.add_argument('-m', '--max-ttl', type=int, default=30, metavar='N',
                        help='maximum TTL, i.e. maximum hop count (default: 30)')
    parser.add_argument('-f', '--first-ttl', type=int, default=1, metavar='N',
                        help='TTL of the first probe (default: 1)')
    parser.add_argument('-s', '--psize', type=int, default=64, metavar='BYTES',
                        help='packet size including the IP header (default: 64)')
    parser.add_argument('-u', '--udp', action='store_true',
                        help='send UDP probes instead of ICMP echo requests')
    parser.add_argument('-n', '--no-dns', action='store_true',
                        help='do not resolve host names, show IP addresses only')
    parser.add_argument('-b', '--show-ips', action='store_true',
                        help='show host name and IP address')
    parser.add_argument('--json', action='store_true',
                        help='print the result as JSON (implies report mode)')
    parser.add_argument('-q', '--quiet', action='store_true',
                        help='do not warn about failed probe sends')
    parser.add_argument('-V', '--version', action='version',
                        version='pymtr %s' % VERSION)
    return parser


def main(argv=None):
    parser = build_parser()
    opt = parser.parse_args(argv)

    if opt.first_ttl < 1 or opt.max_ttl < opt.first_ttl or opt.max_ttl > 255:
        parser.error('--first-ttl/--max-ttl must satisfy 1 <= first <= max <= 255')
    if opt.interval <= 0 or opt.timeout <= 0:
        parser.error('--interval and --timeout must be positive')
    if opt.psize < MIN_PSIZE or opt.psize > 65507:
        parser.error('--psize must be between %d and 65507' % MIN_PSIZE)
    if opt.cycles is not None and opt.cycles < 1:
        parser.error('--cycles must be at least 1')

    if opt.json:
        opt.report = True
    if not opt.report and not sys.stdout.isatty():
        sys.stderr.write('pymtr: stdout is not a terminal, using report mode\n')
        opt.report = True
    if opt.report and opt.cycles is None:
        opt.cycles = 10

    try:
        mtr = Mtr(opt)
    except FatalError as exc:
        sys.stderr.write('pymtr: %s\n' % exc)
        return 1

    terminal = None
    if mtr.keys:
        terminal = RawTerminal(sys.stdin.fileno())
        terminal.enter()

    interrupted = False
    try:
        mtr.run()
    except FatalError as exc:
        sys.stderr.write('pymtr: %s\n' % exc)
        return 1
    except KeyboardInterrupt:
        interrupted = True
    finally:
        if terminal is not None:
            terminal.restore()

    mtr.finish()
    return 130 if interrupted else 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
