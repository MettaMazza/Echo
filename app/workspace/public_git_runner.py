"""Trusted admin Git launcher: workspace sandbox plus public-address transport.

The dispatcher, not tool arguments, supplies the sandbox and workspace roots.
Git and all of its hooks/helpers remain inside the inner sandbox. Only this
fixed transport broker can connect externally; it cannot forward to private,
loopback, link-local or otherwise non-global addresses.
"""
import ipaddress
import json
import os
import select
import shlex
import socket
import socketserver
import subprocess
import sys
import threading
import urllib.parse


def public_addresses(host, port):
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not addresses:
        raise ValueError("No remote address")
    for _, _, _, _, address in addresses:
        ip = ipaddress.ip_address(address[0].split('%')[0])
        if not ip.is_global or ip.is_multicast or getattr(ip, 'ipv4_mapped', None):
            raise ValueError("Git transport cannot access private or local services")
    return addresses


def connect_public(host, port):
    error = None
    # Connect to the validated numeric address, never resolve the name again.
    for family, kind, protocol, _, address in public_addresses(host, port):
        peer = socket.socket(family, kind, protocol)
        peer.settimeout(15)
        try:
            peer.connect(address)
            peer.settimeout(None)
            return peer
        except OSError as exc:
            error = exc
            peer.close()
    raise error or OSError("No reachable Git remote")


def relay(left, right, stopping):
    while not stopping.is_set():
        readable, _, _ = select.select([left, right], [], [], 1)
        for source in readable:
            data = source.recv(65536)
            if not data:
                return
            (right if source is left else left).sendall(data)


class Proxy(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self):
        self.stopping = threading.Event()
        self.capacity = threading.BoundedSemaphore(16)
        super().__init__(('127.0.0.1', 0), Connection)


class Connection(socketserver.BaseRequestHandler):
    def handle(self):
        if not self.server.capacity.acquire(blocking=False):
            return
        peer = None
        try:
            self.request.settimeout(15)
            data = b''
            while b'\r\n\r\n' not in data:
                part = self.request.recv(4096)
                if not part or len(data) + len(part) > 65536:
                    raise ValueError("Invalid proxy request")
                data += part
            head, rest = data.split(b'\r\n\r\n', 1)
            lines = head.split(b'\r\n')
            method, target, version = lines[0].decode('ascii').split(' ', 2)
            url = urllib.parse.urlsplit('//' + target if method == 'CONNECT' else target)
            if not url.hostname or url.username or url.password:
                raise ValueError("Invalid remote")
            if method != 'CONNECT' and url.scheme != 'http':
                raise ValueError("Unsupported proxy request")
            port = url.port or (443 if method == 'CONNECT' else 80)
            peer = connect_public(url.hostname, port)
            if method == 'CONNECT':
                self.request.sendall(b'HTTP/1.1 200 Connection Established\r\n\r\n')
                if rest:
                    peer.sendall(rest)
            else:
                path = urllib.parse.urlunsplit(('', '', url.path or '/', url.query, ''))
                headers = [x for x in lines[1:] if not x.lower().startswith((b'proxy-authorization:', b'proxy-connection:'))]
                peer.sendall(f'{method} {path} {version}\r\n'.encode('ascii') + b'\r\n'.join(headers) + b'\r\n\r\n' + rest)
            self.request.settimeout(None)
            relay(self.request, peer, self.server.stopping)
        except (OSError, ValueError):
            try:
                self.request.sendall(b'HTTP/1.1 403 Git remote unavailable or outside public network scope\r\nConnection: close\r\nContent-Length: 0\r\n\r\n')
            except OSError:
                pass
        finally:
            if peer:
                peer.close()
            self.server.capacity.release()


def main():
    profile, runtime, compiler, workspace, encoded = sys.argv[1:]
    argv = json.loads(encoded)
    if not isinstance(argv, list) or not all(isinstance(x, str) for x in argv):
        raise ValueError("Invalid Git argument vector")
    if argv[:3] == ['--no-pager', '-C', 'echo']:
        # Explicit file import: -I prevents cwd/PYTHONPATH module substitution.
        import importlib.util
        from pathlib import Path
        spec = importlib.util.spec_from_file_location('echo_repository', Path(__file__).with_name('echo_repository.py'))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        try:
            return module.run(argv, profile, runtime, compiler, workspace)
        except (ValueError, OSError) as error:
            print('Echo source repository: ' + str(error), file=sys.stderr)
            return 2
    with Proxy() as proxy:
        port = proxy.server_address[1]
        threading.Thread(target=proxy.serve_forever, daemon=True).start()
        # The inner policy allows only this broker. Git cannot contact local
        # services or bypass address validation through a hook/custom helper.
        child_profile = profile + f'\n(allow network-outbound (remote tcp "localhost:{port}"))\n(allow file-read* (subpath "/private/etc/ssl"))\n'
        command = ['/usr/bin/sandbox-exec', '-D', 'ECHO_RUNTIME=' + runtime,
                   '-D', 'ECHO_ERNOS_RUNTIME=' + compiler, '-D', 'ECHO_WORKSPACE=' + workspace,
                   '-D', 'ECHO_EXECUTABLE=/usr/bin/git', '-p', child_profile, '--', '/usr/bin/git'] + argv
        env = dict(os.environ)
        endpoint = f'http://127.0.0.1:{port}'
        env.update(GIT_SSL_CAINFO='/private/etc/ssl/cert.pem', DEVELOPER_DIR='/Library/Developer/CommandLineTools', HOME=workspace, GIT_CONFIG_NOSYSTEM='1', GIT_TERMINAL_PROMPT='0',
                   http_proxy=endpoint, https_proxy=endpoint, ALL_PROXY=endpoint,
                   HTTP_PROXY=endpoint, HTTPS_PROXY=endpoint, no_proxy='', NO_PROXY='')
        # Fixed argv transport, retaining SSH's normal host-key verification.
        env['GIT_PROXY_COMMAND'] = f'/usr/bin/nc -X connect -x 127.0.0.1:{port}'
        env['GIT_SSH_COMMAND'] = '/usr/bin/ssh -o ' + shlex.quote(f'ProxyCommand=/usr/bin/nc -X connect -x 127.0.0.1:{port} -- %h %p')
        try:
            return subprocess.call(command, env=env)
        finally:
            proxy.stopping.set()
            proxy.shutdown()


if __name__ == '__main__':
    sys.exit(main())
