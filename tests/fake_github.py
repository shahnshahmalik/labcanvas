"""A small stand-in for GitHub: repositories are dicts of path -> text, and every change is a new commit."""

import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote


class FakeGitHub:
    def __init__(self, port=0):
        self.commits, self.heads, self.requests = {}, {}, []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                fake.requests.append(self.path)
                status, body = fake.answer(unquote(self.path.split("?")[0]).strip("/").split("/"))
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass  # the app stops reading when a file is too large

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()

    def push(self, repo: str, files: dict) -> str:
        """`files` replaces everything in the repository, e.g. push("ann/things", {"clock/manifest.json": {...}})."""
        files = {k: (v if isinstance(v, bytes) else v.encode() if isinstance(v, str) else json.dumps(v).encode()) for k, v in files.items()}
        sha = hashlib.sha1(repr((repo, sorted(files.items()), len(self.commits))).encode()).hexdigest()
        self.commits[repo, sha] = files
        self.heads[repo] = sha
        return sha

    def answer(self, p):
        if p[0] == "repos":
            repo, rest = f"{p[1]}/{p[2]}", p[3:]
            if repo not in self.heads:
                return 404, b"{}"
            if not rest:
                return 200, b'{"default_branch": "main"}'
            if rest[0] == "commits":
                sha = self.heads[repo] if rest[1] == "main" else rest[1]
                return (200, json.dumps({"sha": sha}).encode()) if (repo, sha) in self.commits else (404, b"{}")
            return 200, json.dumps({"tree": [{"path": f, "type": "blob"} for f in self.commits[repo, rest[2]]]}).encode()
        files = self.commits.get((f"{p[0]}/{p[1]}", p[2]), {})
        body = files.get("/".join(p[3:]))
        return (404, b"") if body is None else (200, body)
