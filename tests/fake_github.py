"""A small in-memory GitHub: just the calls anki-git makes, with real git blob names."""
import base64, hashlib, json, re, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote


def blob_sha(d): return hashlib.sha1(b"blob %d\0" % len(d) + d).hexdigest()


class FakeGitHub:
    """Tokens: "rw" can write, "ro" can only read. The repo o/private needs one."""

    def __init__(self, files=None, branch="feat/x"):
        self.branch, self.blobs, self.trees, self.commits = branch, {}, {}, {}
        self.head, self.before_ref_update, self.log = "", None, []
        self.protected = False
        self.put(files or {})
        me = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def _go(self):
                n = int(self.headers.get("Content-Length") or 0)
                code, body, extra = me.handle(self.command, unquote(self.path),
                    self.headers.get("Authorization", ""), json.loads(self.rfile.read(n)) if n else None)
                if not isinstance(body, bytes): body = json.dumps(body).encode()
                self.send_response(code)
                for k, v in extra.items(): self.send_header(k, v)
                self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
            do_GET = do_POST = do_PATCH = _go

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def close(self): self.server.shutdown()
    def files(self): return {p: self.blobs[s] for p, s in self.trees[self.commits[self.head]["tree"]].items()}

    def _id(self, x): return hashlib.sha1(repr(x).encode()).hexdigest()

    def _commit(self, tree, message, parent):
        t = self._id(sorted(tree.items())); self.trees[t] = tree
        c = self._id((t, message, parent)); self.commits[c] = {"tree": t, "message": message, "parent": parent}
        return c

    def put(self, changes, message="someone else"):
        tree = dict(self.trees[self.commits[self.head]["tree"]]) if self.head else {}
        for p, d in changes.items():
            if d is None: tree.pop(p)
            else: self.blobs[blob_sha(d)] = d; tree[p] = blob_sha(d)
        self.head = self._commit(tree, message, self.head)

    def handle(self, method, path, auth, body):
        token = auth.replace("Bearer ", "")
        m = re.match(r"/repos/o/(\w+)(.*)$", path)
        if not m: return 404, {}, {}
        repo, rest = m.groups()
        if token == "bad": return 401, {}, {}
        if repo == "limited": return 403, {}, {"X-RateLimit-Remaining": "0"}
        if repo not in ("private", "pub", "empty") or (repo == "private" and not token): return 404, {}, {}
        if repo == "empty" and rest: return 409, {}, {}
        if method != "GET" and token != "rw": return 403, {}, {}
        if not rest: return 200, {"default_branch": self.branch}, {}
        kind, _, arg = rest.replace("/git/", "", 1).partition("/")
        if method == "GET":
            if kind == "ref": return 200, {"object": {"sha": self.head}}, {}
            if kind == "commits": return 200, {"tree": {"sha": self.commits[arg]["tree"]}}, {}
            if kind == "blobs": return (200, self.blobs[arg], {}) if arg in self.blobs else (404, {}, {})
            if kind == "trees":
                ref = arg.split("?")[0]
                tree = self.trees[self.commits[self.head]["tree"] if ref == self.branch else ref]
                return 200, {"tree": [{"type": "blob", "path": p, "sha": s, "size": len(self.blobs[s])}
                                      for p, s in tree.items()]}, {}
        if kind == "blobs":
            d = base64.b64decode(body["content"]); self.blobs[blob_sha(d)] = d
            return 201, {"sha": blob_sha(d)}, {}
        if kind == "trees":
            tree = dict(self.trees[body["base_tree"]])
            for e in body["tree"]:
                if e["sha"] is None:
                    if e["path"] not in tree: return 422, {}, {}
                    del tree[e["path"]]
                else: tree[e["path"]] = e["sha"]
            t = self._id(sorted(tree.items())); self.trees[t] = tree
            return 201, {"sha": t}, {}
        if kind == "commits":
            c = self._id((body["tree"], body["message"], body["parents"][0]))
            self.commits[c] = {"tree": body["tree"], "message": body["message"], "parent": body["parents"][0]}
            return 201, {"sha": c}, {}
        if kind == "refs":
            if self.before_ref_update: f, self.before_ref_update = self.before_ref_update, None; f()
            if self.protected or self.commits[body["sha"]]["parent"] != self.head: return 422, {}, {}
            self.head = body["sha"]; self.log.append(self.commits[self.head]["message"])
            return 200, {}, {}
        return 404, {}, {}
