package pysdk_test

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/coder/websocket"

	pysdk "github.com/Tensorbaseai/tensorbase-backend/sdk/python"
)

// The runner tests run tensorbase/_runner.py with the host's python3 (no container).

const testApp = `
import asyncio, os, time
import tensorbase as tb

app = tb.App("t")


def load():
    return {"loaded": 7}


@app.function(on_start=load)
def f(x, context=None):
    return {"x": x, "start": context.on_start_value["loaded"]}


@app.function()
def gen(n):
    for i in range(n):
        yield i


@app.function()
def tup(a):
    return (a, b"raw")


@app.function()
def save(text):
    return tb.Output.save(text.encode(), "../hello.txt")


@app.cls()
class Model:
    @tb.enter
    def setup(self):
        self.n = 41

    @tb.enter(snap=False)
    def late(self):
        self.late_runs = getattr(self, "late_runs", 0) + 1

    @tb.method()
    def predict(self, x):
        return {"v": self.n + x, "late": self.late_runs}

    @tb.method()
    def stream(self, n):
        for i in range(n):
            yield {"i": i}

    @tb.exit
    def bye(self):
        with open(os.environ["EXIT_FILE"], "w") as fh:
            fh.write("bye")


async def child_send(scope, receive, send):
    if scope["type"] != "http":
        return
    await receive()
    tb.Output.save(b"x", "child.txt")

    async def respond():
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"streamed"})

    await asyncio.get_running_loop().create_task(respond())


async def ws_app(scope, receive, send):
    if scope["type"] == "lifespan":
        while True:
            m = await receive()
            if m["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            else:
                await send({"type": "lifespan.shutdown.complete"})
                return
    if scope["type"] == "http":
        await receive()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})
        return
    await receive()
    await send({"type": "websocket.accept", "subprotocol": (scope["subprotocols"] or [None])[0]})
    while True:
        m = await receive()
        if m["type"] == "websocket.disconnect":
            return
        data = m.get("text") if m.get("text") is not None else m["bytes"].decode()
        if data == "bye":
            await send({"type": "websocket.close", "code": 4000})
            return
        await send({"type": "websocket.send", "text": "echo:" + data})


from dataclasses import dataclass
from typing import List


@dataclass
class Order:
    customer: str
    items: List[str]
    rush: bool = False


@dataclass
class Receipt:
    customer: str
    count: int


@app.endpoint(inputs=Order, outputs=Receipt)
def order(o):
    if o.customer == "broken":
        return {"customer": o.customer}
    return Receipt(customer=o.customer, count=len(o.items) * (2 if o.rush else 1))


def load_greeting():
    return "hello"


@app.realtime(on_start=load_greeting)
def chat(message, context):
    if message == "boom":
        raise ValueError("boom")
    if message == "quiet":
        return None
    if isinstance(message, bytes):
        return message[::-1]
    if isinstance(message, dict) and "count" in message:
        return ({"i": i} for i in range(message["count"]))
    return context.on_start_value + " " + str(message)
`

type runner struct {
	t    *testing.T
	cmd  *exec.Cmd
	addr string
	logs *strings.Builder
}

func freePort(t *testing.T) int {
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer l.Close()
	return l.Addr().(*net.TCPAddr).Port
}

func startRunner(t *testing.T, kind, handler string, env ...string) *runner {
	t.Helper()
	return startRunnerWith(t, map[string]string{"app.py": testApp}, kind, handler, env...)
}

func startRunnerWith(t *testing.T, files map[string]string, kind, handler string, env ...string) *runner {
	t.Helper()
	py, err := exec.LookPath("python3")
	if err != nil {
		t.Skip("python3 not installed")
	}
	base := t.TempDir()
	if err := pysdk.WriteTo(filepath.Join(base, "rt")); err != nil {
		t.Fatal(err)
	}
	code := filepath.Join(base, "code")
	_ = os.MkdirAll(code, 0o755)
	for name, src := range files {
		if err := os.WriteFile(filepath.Join(code, name), []byte(src), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	port := freePort(t)
	cmd := exec.Command(py, "-u", "-m", "tensorbase._runner")
	cmd.Env = append(os.Environ(), "PYTHONPATH="+filepath.Join(base, "rt"), "TB_CONTAINER=1", "TB_KIND="+kind, "TB_HANDLER="+handler,
		"TB_CODE_DIR="+code, fmt.Sprintf("TB_LISTEN=tcp:127.0.0.1:%d", port), "TB_OUTPUT_DIR="+filepath.Join(base, "out"),
		"TB_CONCURRENCY=4")
	cmd.Env = append(cmd.Env, env...)
	logs := &strings.Builder{}
	cmd.Stdout, cmd.Stderr = logs, logs
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	r := &runner{t: t, cmd: cmd, addr: fmt.Sprintf("127.0.0.1:%d", port), logs: logs}
	t.Cleanup(func() {
		_ = cmd.Process.Kill()
		_, _ = cmd.Process.Wait()
		if t.Failed() {
			t.Log(logs.String())
		}
	})
	r.waitHealthy()
	return r
}

func (r *runner) waitHealthy() {
	r.t.Helper()
	for i := 0; i < 100; i++ {
		res, err := http.Get("http://" + r.addr + "/__tb/health")
		if err == nil {
			res.Body.Close()
			if res.StatusCode == 200 {
				return
			}
		}
		time.Sleep(100 * time.Millisecond)
	}
	r.t.Fatalf("runner not healthy:\n%s", r.logs.String())
}

func (r *runner) invoke(body string, hdr ...string) map[string]any {
	r.t.Helper()
	req, _ := http.NewRequest("POST", "http://"+r.addr+"/__tb/invoke", strings.NewReader(body))
	for i := 0; i+1 < len(hdr); i += 2 {
		req.Header.Set(hdr[i], hdr[i+1])
	}
	res, err := http.DefaultClient.Do(req)
	if err != nil {
		r.t.Fatal(err)
	}
	defer res.Body.Close()
	var out map[string]any
	if err := json.NewDecoder(res.Body).Decode(&out); err != nil {
		r.t.Fatal(err)
	}
	return out
}

func pickled(t *testing.T, expr string) string {
	out, err := exec.Command("python3", "-c", "import pickle,base64;print(base64.b64encode(pickle.dumps("+expr+")).decode())").Output()
	if err != nil {
		t.Fatal(err)
	}
	return strings.TrimSpace(string(out))
}

func TestRunnerOnStartContext(t *testing.T) {
	r := startRunner(t, "function", "app:f")
	got := r.invoke(`{"args":[3]}`)
	res, _ := got["result"].(map[string]any)
	if res["x"] != float64(3) || res["start"] != float64(7) {
		t.Fatalf("got %v", got)
	}
	// Pickled arguments.
	got = r.invoke(fmt.Sprintf(`{"pickle":%q}`, pickled(t, "((5,), {})")))
	if res, _ := got["result"].(map[string]any); res["x"] != float64(5) {
		t.Fatalf("pickled input: %v", got)
	}
	// Unknown methods on a function.
	got = r.invoke(`{"args":[1],"method":"nope"}`)
	if e, _ := got["error"].(map[string]any); e["type"] != "MethodNotFound" {
		t.Fatalf("method on a function: %v", got)
	}
}

func TestRunnerPickleResults(t *testing.T) {
	r := startRunner(t, "function", "app:tup")
	got := r.invoke(`{"args":[1],"accept_pickle":true}`)
	if got["result_pickle"] == nil || got["result"] != nil {
		t.Fatalf("a tuple with bytes should come back pickled: %v", got)
	}
	got = r.invoke(`{"args":[1]}`)
	if _, ok := got["result"].([]any); !ok {
		t.Fatalf("callers that do not accept pickle get JSON: %v", got)
	}
}

func TestRunnerGenerators(t *testing.T) {
	r := startRunner(t, "function", "app:gen")
	got := r.invoke(`{"args":[3]}`)
	if fmt.Sprint(got["result"]) != "[0 1 2]" {
		t.Fatalf("a generator without stream returns a list: %v", got)
	}
	res, err := http.Post("http://"+r.addr+"/__tb/invoke", "application/json", strings.NewReader(`{"args":[3],"stream":true}`))
	if err != nil {
		t.Fatal(err)
	}
	defer res.Body.Close()
	if res.Header.Get("Content-Type") != "application/x-ndjson" {
		t.Fatalf("content type %q", res.Header.Get("Content-Type"))
	}
	var lines []string
	sc := bufio.NewScanner(res.Body)
	for sc.Scan() {
		lines = append(lines, sc.Text())
	}
	if len(lines) != 4 || lines[0] != `{"item": 0}` || lines[2] != `{"item": 2}` || !strings.Contains(lines[3], `"done": true`) {
		t.Fatalf("stream: %q", lines)
	}
}

func TestRunnerOutputs(t *testing.T) {
	r := startRunner(t, "function", "app:save")
	base := "https://files.example.test/out_abcdefghijklmnopqrstuvwx"
	got := r.invoke(`{"args":["hello"]}`, "X-Tb-Output-Base", base)
	if got["result"] != base+"/hello.txt" {
		t.Fatalf("url %v", got)
	}
	outs, _ := got["outputs"].([]any)
	if len(outs) != 1 || outs[0].(map[string]any)["size"] != float64(5) || outs[0].(map[string]any)["content_type"] != "text/plain" {
		t.Fatalf("outputs %v", got["outputs"])
	}
	res, err := http.Get("http://" + r.addr + "/__tb/outputs/out_abcdefghijklmnopqrstuvwx/hello.txt")
	if err != nil {
		t.Fatal(err)
	}
	b, _ := io.ReadAll(res.Body)
	res.Body.Close()
	if string(b) != "hello" {
		t.Fatalf("output body %q", b)
	}
	for _, bad := range []string{"/__tb/outputs/out_abcdefghijklmnopqrstuvwx/..%2Fapp.py", "/__tb/outputs/evil/hello.txt"} {
		res, err := http.Get("http://" + r.addr + bad)
		if err != nil {
			t.Fatal(err)
		}
		res.Body.Close()
		if res.StatusCode != 404 {
			t.Fatalf("%s: %d", bad, res.StatusCode)
		}
	}
	// Without a call context Output.save fails.
	got = r.invoke(`{"args":["x"]}`)
	if e, _ := got["error"].(map[string]any); e == nil || !strings.Contains(fmt.Sprint(e["message"]), "only while a call") {
		t.Fatalf("save without output base: %v", got)
	}
}

func TestRunnerClassSnapshotAndExit(t *testing.T) {
	exitFile := filepath.Join(t.TempDir(), "exit")
	r := startRunner(t, "function", "app:Model", "TB_MEMORY_SNAPSHOT=1", "EXIT_FILE="+exitFile)
	got := r.invoke(`{"args":[1],"method":"predict"}`)
	if res, _ := got["result"].(map[string]any); res["v"] != float64(42) || res["late"] != float64(1) {
		t.Fatalf("predict: %v", got)
	}
	if got := r.invoke(`{"args":[1]}`); got["error"] == nil {
		t.Fatalf("a class with several methods needs a method name: %v", got)
	}
	res, err := http.Post("http://"+r.addr+"/__tb/snapshot", "application/json", nil)
	if err != nil {
		t.Fatal(err)
	}
	res.Body.Close()
	if res.StatusCode != 200 {
		t.Fatalf("snapshot prepare: %d", res.StatusCode)
	}
	time.Sleep(200 * time.Millisecond)
	if c, err := net.DialTimeout("tcp", r.addr, time.Second); err == nil {
		c.Close()
		t.Fatal("the runner still listens while a snapshot is prepared")
	}
	_ = r.cmd.Process.Signal(syscall.SIGUSR1)
	r.waitHealthy()
	got = r.invoke(`{"args":[2],"method":"predict"}`)
	if res, _ := got["result"].(map[string]any); res["late"] != float64(2) {
		t.Fatalf("enter(snap=False) should run again after a restore: %v", got)
	}
	_ = r.cmd.Process.Signal(syscall.SIGTERM)
	done := make(chan error, 1)
	go func() { done <- r.cmd.Wait() }()
	select {
	case <-done:
	case <-time.After(10 * time.Second):
		t.Fatal("runner did not exit on SIGTERM")
	}
	if b, _ := os.ReadFile(exitFile); string(b) != "bye" {
		t.Fatalf("exit hook did not run: %q", b)
	}
}

func TestRunnerEndpointStream(t *testing.T) {
	r := startRunner(t, "endpoint", "app:gen")
	res, err := http.Post("http://"+r.addr+"/", "application/json", strings.NewReader(`{"n":3}`))
	if err != nil {
		t.Fatal(err)
	}
	b, _ := io.ReadAll(res.Body)
	res.Body.Close()
	if string(b) != "0\n1\n2\n" {
		t.Fatalf("endpoint stream %q", b)
	}
}

func TestRunnerASGIWebSocket(t *testing.T) {
	r := startRunner(t, "asgi", "app:ws_app")
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	c, res, err := websocket.Dial(ctx, "ws://"+r.addr+"/ws?x=1", &websocket.DialOptions{Subprotocols: []string{"chat"}})
	if err != nil {
		t.Fatal(err)
	}
	if res.Header.Get("Sec-WebSocket-Protocol") != "chat" {
		t.Fatalf("subprotocol %q", res.Header.Get("Sec-WebSocket-Protocol"))
	}
	c.SetReadLimit(1 << 20)
	big := strings.Repeat("x", 70000) // a 64-bit length frame
	for _, msg := range []string{"hi", big} {
		if err := c.Write(ctx, websocket.MessageText, []byte(msg)); err != nil {
			t.Fatal(err)
		}
		_, data, err := c.Read(ctx)
		if err != nil || string(data) != "echo:"+msg {
			t.Fatalf("echo: %v %d bytes", err, len(data))
		}
	}
	if err := c.Write(ctx, websocket.MessageBinary, []byte("bin")); err != nil {
		t.Fatal(err)
	}
	if _, data, err := c.Read(ctx); err != nil || string(data) != "echo:bin" {
		t.Fatalf("binary echo: %v %q", err, data)
	}
	_ = c.Write(ctx, websocket.MessageText, []byte("bye"))
	_, _, err = c.Read(ctx)
	if websocket.CloseStatus(err) != 4000 {
		t.Fatalf("close status: %v", err)
	}
	// Plain HTTP still works on the same app.
	hres, err := http.Get("http://" + r.addr + "/")
	if err != nil {
		t.Fatal(err)
	}
	hb, _ := io.ReadAll(hres.Body)
	hres.Body.Close()
	if string(hb) != "ok" {
		t.Fatalf("http %q", hb)
	}
}

func TestRunnerSchemas(t *testing.T) {
	r := startRunner(t, "endpoint", "app:order")
	post := func(body string) (int, map[string]any) {
		t.Helper()
		res, err := http.Post("http://"+r.addr+"/", "application/json", strings.NewReader(body))
		if err != nil {
			t.Fatal(err)
		}
		defer res.Body.Close()
		var out map[string]any
		_ = json.NewDecoder(res.Body).Decode(&out)
		return res.StatusCode, out
	}
	if st, out := post(`{"customer":"ann","items":["a","b"],"rush":true}`); st != 200 || out["count"] != float64(4) || out["customer"] != "ann" {
		t.Fatalf("valid: %d %v", st, out)
	}
	st, out := post(`{"items":"x","extra":1}`)
	details, _ := out["details"].([]any)
	if st != 422 || len(details) != 3 {
		t.Fatalf("invalid: %d %v", st, out)
	}
	if st, out := post(`{"customer":"broken","items":[]}`); st != 500 || !strings.Contains(fmt.Sprint(out["error"]), "invalid output") {
		t.Fatalf("bad output: %d %v", st, out)
	}
	// Calls through /__tb/invoke get a ValidationError with details.
	inv := r.invoke(`{"kwargs":{"customer":7,"items":[]}}`)
	e, _ := inv["error"].(map[string]any)
	if e["type"] != "ValidationError" || e["details"] == nil {
		t.Fatalf("invoke: %v", inv)
	}
	inv = r.invoke(`{"args":[{"customer":"bo","items":["x"]}]}`)
	if res, _ := inv["result"].(map[string]any); res["count"] != float64(1) {
		t.Fatalf("invoke with one object: %v", inv)
	}
}

func TestRunnerRealtime(t *testing.T) {
	r := startRunner(t, "asgi", "app:chat")
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	c, _, err := websocket.Dial(ctx, "ws://"+r.addr+"/", nil)
	if err != nil {
		t.Fatal(err)
	}
	defer c.CloseNow()
	send := func(typ websocket.MessageType, msg string) {
		t.Helper()
		if err := c.Write(ctx, typ, []byte(msg)); err != nil {
			t.Fatal(err)
		}
	}
	read := func() (websocket.MessageType, string) {
		t.Helper()
		typ, data, err := c.Read(ctx)
		if err != nil {
			t.Fatal(err)
		}
		return typ, string(data)
	}
	// Text that is not JSON arrives as str; on_start ran once.
	send(websocket.MessageText, "world")
	if typ, m := read(); typ != websocket.MessageText || m != "hello world" {
		t.Fatalf("text: %v %q", typ, m)
	}
	// None answers nothing, so the next answer is for the next message; errors keep the connection.
	send(websocket.MessageText, "quiet")
	send(websocket.MessageText, "boom")
	if _, m := read(); m != `{"error": {"type": "ValueError", "message": "boom"}}` {
		t.Fatalf("error: %q", m)
	}
	// JSON is decoded; a generator answers once per item.
	send(websocket.MessageText, `{"count": 3}`)
	for i := 0; i < 3; i++ {
		if _, m := read(); m != fmt.Sprintf(`{"i": %d}`, i) {
			t.Fatalf("item %d: %q", i, m)
		}
	}
	// Binary in, binary out.
	send(websocket.MessageBinary, "abc")
	if typ, m := read(); typ != websocket.MessageBinary || m != "cba" {
		t.Fatalf("binary: %v %q", typ, m)
	}
	_ = c.Close(websocket.StatusNormalClosure, "")

	// A POST is one message.
	res, err := http.Post("http://"+r.addr+"/", "text/plain", strings.NewReader("http"))
	if err != nil {
		t.Fatal(err)
	}
	b, _ := io.ReadAll(res.Body)
	res.Body.Close()
	if res.StatusCode != 200 || string(b) != "hello http" {
		t.Fatalf("POST: %d %q", res.StatusCode, b)
	}
	res, err = http.Post("http://"+r.addr+"/", "application/json", strings.NewReader(`{"count": 2}`))
	if err != nil {
		t.Fatal(err)
	}
	b, _ = io.ReadAll(res.Body)
	res.Body.Close()
	if res.Header.Get("Content-Type") != "application/x-ndjson" || string(b) != "{\"i\": 0}\n{\"i\": 1}\n" {
		t.Fatalf("POST stream: %q %q", res.Header.Get("Content-Type"), b)
	}
	res, err = http.Get("http://" + r.addr + "/")
	if err != nil {
		t.Fatal(err)
	}
	res.Body.Close()
	if res.StatusCode != 426 {
		t.Fatalf("GET: %d", res.StatusCode)
	}
}

func TestRunnerShell(t *testing.T) {
	r := startRunner(t, "shell", "")
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	c, _, err := websocket.Dial(ctx, "ws://"+r.addr+"/__tb/shell?cols=100&rows=30", &websocket.DialOptions{Subprotocols: []string{"tensorbase.pty"}})
	if err != nil {
		t.Fatal(err)
	}
	c.SetReadLimit(1 << 20)
	if err := c.Write(ctx, websocket.MessageText, []byte(`{"resize":[120,40]}`)); err != nil {
		t.Fatal(err)
	}
	if err := c.Write(ctx, websocket.MessageBinary, []byte("stty size; echo marker-$((40+2)); exit 3\n")); err != nil {
		t.Fatal(err)
	}
	var out strings.Builder
	exit := -1
	for exit < 0 {
		typ, data, err := c.Read(ctx)
		if err != nil {
			t.Fatalf("read: %v (output so far %q)", err, out.String())
		}
		if typ == websocket.MessageText {
			var m struct {
				Exit *int `json:"exit"`
			}
			if json.Unmarshal(data, &m) == nil && m.Exit != nil {
				exit = *m.Exit
			}
			continue
		}
		out.WriteString(string(data))
	}
	if exit != 3 || !strings.Contains(out.String(), "marker-42") || !strings.Contains(out.String(), "40 120") {
		t.Fatalf("exit %d, output %q", exit, out.String())
	}
}

// An ASGI app that sends from a child task (as streaming responses do) still gets its outputs.
func TestRunnerASGIOutputsFromChildTask(t *testing.T) {
	r := startRunner(t, "asgi", "app:child_send")
	req, _ := http.NewRequest("GET", "http://"+r.addr+"/", nil)
	req.Header.Set("X-Tb-Output-Base", "https://files.example.test/out_abcdefghijklmnopqrstuvwx")
	res, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	b, _ := io.ReadAll(res.Body)
	res.Body.Close()
	if res.StatusCode != 200 || !strings.Contains(res.Header.Get("X-Tb-Outputs"), `"name":"child.txt"`) || string(b) != "streamed" {
		t.Fatalf("%d %q %q", res.StatusCode, res.Header.Get("X-Tb-Outputs"), b)
	}
}
