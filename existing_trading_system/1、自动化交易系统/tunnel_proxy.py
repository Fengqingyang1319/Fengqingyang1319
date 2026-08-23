#!/usr/bin/env python3
"""公开反向代理（无密码保护）— 支持微信/手机浏览器

直接转发到 Web 面板，无需任何认证。
"""

import http.server
import urllib.request
import sys

LOCAL_PORT = 8093
TARGET_PORT = 8092


class AuthProxy(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.handle_request()

    def do_POST(self):
        self.handle_request()

    def handle_request(self):
        # 无认证：任何请求直接转发
        path = self.path
        target_url = f"http://127.0.0.1:{TARGET_PORT}{path}"
        try:
            req = urllib.request.Request(target_url, method=self.command)
            for key, val in self.headers.items():
                if key.lower() not in ('host', 'connection'):
                    req.add_header(key, val)

            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length) if content_length > 0 else None
            if body:
                req.data = body

            with urllib.request.urlopen(req, timeout=30) as resp:
                self.send_response(resp.status)
                for key, val in resp.headers.items():
                    if key.lower() not in ('transfer-encoding', 'connection'):
                        self.send_header(key, val)
                self.end_headers()
                self.wfile.write(resp.read())
        except urllib.error.HTTPError as e:
            self.send_response(e.code)
            self.end_headers()
            self.wfile.write(e.read())
        except Exception as e:
            self.send_response(502)
            self.end_headers()
            self.wfile.write(f"Proxy error: {e}".encode())

    def log_message(self, format, *args):
        sys.stderr.write(f"[proxy] {self.client_address[0]} {args[0]}\n")


if __name__ == '__main__':
    server = http.server.HTTPServer(('0.0.0.0', LOCAL_PORT), AuthProxy)
    print(f"🌐 公开代理运行中: 0.0.0.0:{LOCAL_PORT} → localhost:{TARGET_PORT}")
    print(f"   无密码保护，任意访问均可直接进入面板")
    server.serve_forever()
