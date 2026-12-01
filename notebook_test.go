package pysdk_test

import (
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	pysdk "github.com/Tensorbaseai/tensorbase-backend/sdk/python"
)

// notebookScript runs "cells" the way IPython does (compiled under a cell name registered in
// linecache, executed in a file-less __main__), deploys the app against a fake API and prints
// what reached it.
const notebookScript = `
import gzip, io, json, linecache, sys, tarfile, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

cells = [
"""
import json, math
import statistics as st
from dataclasses import dataclass
import tensorbase as tb
app = tb.App("nb")
SCALE = 3
""",
"""
@dataclass
class Point:
    x: float
    y: float

def helper(p):
    return math.hypot(p.x, p.y) * SCALE

def load():
    return {"offset": 1}
""",
"""
@app.function(inputs=Point, on_start=load)
def dist(p, context):
    return {"d": helper(p) + context.on_start_value["offset"], "mean": st.mean([1, 2, 3]), "j": json.dumps([1])}

@app.realtime()
def echo(m):
    return m
""",
"""
bad_app = tb.App("bad")
handle = open(__import__("os").devnull)

@bad_app.function()
def uses_file():
    return handle.read()
""",
]
main = sys.modules["__main__"]
for i, src in enumerate(cells):
    name = f"<ipython-input-{i}>"
    linecache.cache[name] = (len(src), None, src.splitlines(True), name)
    exec(compile(src, name, "exec"), vars(main))

requests, uploads = [], {}

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def reply(self, obj):
        b = json.dumps(obj).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""
    def do_GET(self):
        self.reply({"items": []})
    def do_PUT(self):
        uploads["bundle"] = self.body(); self.send_response(200); self.send_header("Content-Length", "0"); self.end_headers()
    def do_POST(self):
        raw = self.body()
        body = json.loads(raw) if raw else {}
        requests.append({"path": self.path, "body": body})
        if self.path.endswith("/uploads"):
            return self.reply({"object_id": "obj_1", "exists": False, "put_url": f"http://127.0.0.1:{srv.server_port}/put"})
        if self.path.endswith("/apps"):
            return self.reply({"id": "app_1"})
        return self.reply({"id": "dep_" + body["name"], "name": body["name"], "kind": body["kind"], "version": 1})

srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
client = tb.Client(api_url=f"http://127.0.0.1:{srv.server_port}", token="tbk_test", workspace="ws")
app.client = client
deps = app.deploy(quiet=True)
with tarfile.open(fileobj=io.BytesIO(gzip.decompress(uploads["bundle"]))) as tf:
    names = tf.getnames()
    source = tf.extractfile("tb_notebook.py").read().decode()
err = ""
bad_app.client = client
try:
    bad_app.deploy(quiet=True)
except Exception as e:
    err = f"{type(e).__name__}: {e}"
print(json.dumps({"names": names, "source": source, "requests": requests, "deps": [d["id"] for d in deps], "error": err}))
`

func TestNotebookDeploy(t *testing.T) {
	py, err := exec.LookPath("python3")
	if err != nil {
		t.Skip("python3 not installed")
	}
	base := t.TempDir()
	if err := pysdk.WriteTo(filepath.Join(base, "rt")); err != nil {
		t.Fatal(err)
	}
	cmd := exec.Command(py, "-")
	cmd.Stdin = strings.NewReader(notebookScript)
	cmd.Dir = t.TempDir()
	cmd.Env = append(os.Environ(), "PYTHONPATH="+filepath.Join(base, "rt"))
	out, err := cmd.Output()
	if err != nil {
		var stderr string
		if ee, ok := err.(*exec.ExitError); ok {
			stderr = string(ee.Stderr)
		}
		t.Fatalf("notebook script: %v\n%s", err, stderr)
	}
	var res struct {
		Names    []string `json:"names"`
		Source   string   `json:"source"`
		Requests []struct {
			Path string         `json:"path"`
			Body map[string]any `json:"body"`
		} `json:"requests"`
		Deps  []string `json:"deps"`
		Error string   `json:"error"`
	}
	if err := json.Unmarshal(out, &res); err != nil {
		t.Fatalf("%v: %s", err, out)
	}
	t.Logf("generated module:\n%s", res.Source)
	if len(res.Names) != 1 || res.Names[0] != "tb_notebook.py" {
		t.Fatalf("bundle: %v", res.Names)
	}
	for _, want := range []string{"import math", "import statistics as st", "from dataclasses import dataclass", "SCALE = 3",
		"class Point", "def helper(p)", "def load()", "def dist(p, context)", "dist.__tb_on_start__ = load",
		"dist.__tb_inputs__ = Point", "echo.__tb_kind__ = 'realtime'"} {
		if !strings.Contains(res.Source, want) {
			t.Errorf("generated module lacks %q", want)
		}
	}
	if strings.Contains(res.Source, "@app.") || strings.Contains(res.Source, "uses_file") {
		t.Error("registration decorators or other apps' functions leaked into the module")
	}
	kinds := map[string]string{}
	for _, r := range res.Requests {
		if strings.HasSuffix(r.Path, "/deployments") {
			kinds[fmt.Sprint(r.Body["handler"])] = fmt.Sprint(r.Body["kind"])
			if r.Body["code_object_id"] != "obj_1" || r.Body["app"] != nil {
				t.Errorf("deployment body: %v", r.Body)
			}
		}
	}
	if kinds["tb_notebook:dist"] != "function" || kinds["tb_notebook:echo"] != "asgi" || len(res.Deps) != 2 {
		t.Fatalf("deployments: %v %v", kinds, res.Deps)
	}
	if !strings.Contains(res.Error, "NotebookCodeError") || !strings.Contains(res.Error, "'handle'") {
		t.Fatalf("unsendable global: %q", res.Error)
	}

	// The generated module runs in the real runner: schema, on_start and helpers included.
	r := startRunnerWith(t, map[string]string{"tb_notebook.py": res.Source}, "function", "tb_notebook:dist")
	inv := r.invoke(`{"kwargs":{"x":3,"y":4}}`)
	got, _ := inv["result"].(map[string]any)
	if got["d"] != float64(16) || got["mean"] != float64(2) || got["j"] != "[1]" {
		t.Fatalf("invoke: %v", inv)
	}
	if inv := r.invoke(`{"kwargs":{"x":"no"}}`); fmt.Sprint(inv["error"]) == "<nil>" {
		t.Fatalf("schema not applied: %v", inv)
	}
	_ = http.StatusOK
}
