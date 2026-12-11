#!/usr/bin/env python3
"""Minimal STUN server for the GenieACS lab (Termux, UDP).

Usage: stun_server.py [listen-ip] [port]
Defaults: listen-ip=0.0.0.0, port=3478

Replies to STUN Binding Requests (type 0x0001, magic cookie 0x2112A442,
message length >= 20) with a Binding Success (0x0101) carrying the same
transaction ID and one XOR-MAPPED-ADDRESS attribute (0x0020) with family
0x01 (IPv4), XOR'd port and IPv4 address. Ignores everything else.
Prints one log line per request with flush=True.
"""

import socket
import struct
import sys
from datetime import datetime, timezone

STUN_MAGIC_COOKIE = 0x2112A442
STUN_BINDING_REQUEST = 0x0001
STUN_BINDING_SUCCESS = 0x0101
XOR_MAPPED_ADDRESS = 0x0020
MAPPED_ADDRESS = 0x0001


def main(argv):
    listen_ip = "0.0.0.0"
    port = 3478
    if len(argv) >= 2:
        listen_ip = argv[1]
    if len(argv) >= 3:
        port = int(argv[2])

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((listen_ip, port))

    while True:
        data, addr = sock.recvfrom(2048)
        if len(data) < 20:
            continue
        msg_type, msg_length, magic_cookie, txn_id = struct.unpack("!HHI12s", data[:20])
        if msg_type != STUN_BINDING_REQUEST or magic_cookie != STUN_MAGIC_COOKIE:
            continue

        # Log raw request and attribute types/lengths after the 20-byte header.
        attr_list = []
        off = 20
        while off + 4 <= len(data):
            a_type, a_len = struct.unpack("!HH", data[off:off + 4])
            attr_list.append("0x%04x(len %d)" % (a_type, a_len))
            off += 4 + ((a_len + 3) & ~3)
        print("%s STUN Binding Request from %s:%d -> Binding Success req=%s attrs=%s" % (
            datetime.now(timezone.utc).isoformat(), addr[0], addr[1], data.hex(), " ".join(attr_list)), flush=True)

        # XOR-MAPPED-ADDRESS attribute: reserved=0x00, family=0x01 (RFC 5389),
        # XOR'd port, XOR'd IPv4.
        client_ip = socket.inet_aton(addr[0])
        xor_ip = struct.unpack("!I", client_ip)[0] ^ STUN_MAGIC_COOKIE
        xor_port = addr[1] ^ (STUN_MAGIC_COOKIE >> 16)
        xor_value = struct.pack("!BBH4s", 0x00, 0x01, xor_port, struct.pack("!I", xor_ip))
        xor_attr = struct.pack("!HH", XOR_MAPPED_ADDRESS, len(xor_value)) + xor_value

        # MAPPED-ADDRESS attribute: reserved=0x00, family=0x01, plain port,
        # plain IPv4.
        mapped_value = struct.pack("!BBH4s", 0x00, 0x01, addr[1], client_ip)
        mapped_attr = struct.pack("!HH", MAPPED_ADDRESS, len(mapped_value)) + mapped_value

        attrs = xor_attr + mapped_attr

        # Binding Success response, header message-length = byte length of attrs.
        resp = struct.pack("!HHI12s", STUN_BINDING_SUCCESS, len(attrs), STUN_MAGIC_COOKIE, txn_id)
        resp += attrs

        sock.sendto(resp, addr)


if __name__ == "__main__":
    main(sys.argv)
