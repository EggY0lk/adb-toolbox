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

STUN_MAGIC_COOKIE = 0x2112A442
STUN_BINDING_REQUEST = 0x0001
STUN_BINDING_SUCCESS = 0x0101
XOR_MAPPED_ADDRESS = 0x0020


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

        # Binding Success response, same transaction ID.
        resp = struct.pack("!HHI12s", STUN_BINDING_SUCCESS, 0, STUN_MAGIC_COOKIE, txn_id)

        # XOR-MAPPED-ADDRESS attribute: family=0x01, pad=0x00, XOR'd port, XOR'd IPv4.
        client_ip = socket.inet_aton(addr[0])
        xor_ip = struct.unpack("!I", client_ip)[0] ^ STUN_MAGIC_COOKIE
        xor_port = addr[1] ^ (STUN_MAGIC_COOKIE >> 16)
        attr = struct.pack("!BBH4s", 0x01, 0x00, xor_port, struct.pack("!I", xor_ip))
        resp += struct.pack("!HH", XOR_MAPPED_ADDRESS, len(attr)) + attr

        sock.sendto(resp, addr)
        print("STUN Binding Request from %s:%d -> Binding Success" % (addr[0], addr[1]), flush=True)


if __name__ == "__main__":
    main(sys.argv)
