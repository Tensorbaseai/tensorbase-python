package pysdk_test

import (
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"testing"

	pysdk "github.com/Tensorbaseai/tensorbase-backend/sdk/python"
)

// A Service is a deployment body without code: kind service, port, command and image id. Only the
// body is checked here; deploy() needs a gateway.
func TestServiceManifest(t *testing.T) {
	py, err := exec.LookPath("python3")
	if err != nil {
		t.Skip("python3 not installed")
	}
	dir := t.TempDir()
	if err := pysdk.WriteTo(filepath.Join(dir, "rt")); err != nil {
		t.Fatal(err)
	}
	const script = `
import json
import tensorbase as tb

svc = tb.Service(
    "qwen", app="llm", image="vllm/vllm-openai:v0.34.0",
    command='exec vllm serve m --api-key "$VLLM_API_KEY"', port=8000,
    gpu="RTXPRO6000", memory="8Gi", volumes=[tb.Volume("hf", "/models")],
    env={"HF_HOME": "/models"}, secrets=["VLLM_API_KEY"],
    keep_warm_seconds=30, max_containers=1,
)
print(json.dumps(svc.manifest()))
`
	cmd := exec.Command(py, "-c", script)
	cmd.Env = append(os.Environ(), "PYTHONPATH="+filepath.Join(dir, "rt"))
	out, err := cmd.Output()
	if err != nil {
		t.Fatalf("%v: %s", err, out)
	}
	var m struct {
		Kind        string `json:"kind"`
		Port        int    `json:"port"`
		Auth        string `json:"auth"`
		Command     []string
		Resources   map[string]any
		Autoscaling struct {
			MinContainers int `json:"min_containers"`
			MaxContainers int `json:"max_containers"`
			KeepWarm      int `json:"keep_warm_seconds"`
		}
		Secrets []string
		Volumes []struct {
			Volume    string `json:"volume"`
			MountPath string `json:"mount_path"`
		}
	}
	if err := json.Unmarshal(out, &m); err != nil {
		t.Fatalf("%v: %s", err, out)
	}
	if m.Kind != "service" || m.Port != 8000 || m.Auth != "public" {
		t.Fatalf("kind/port/auth: %+v", m)
	}
	if len(m.Command) != 3 || m.Command[0] != "sh" || m.Command[1] != "-c" || m.Command[2] == "" {
		t.Fatalf("command should be one shell line: %q", m.Command)
	}
	if m.Resources["gpu"] != "RTXPRO6000" || m.Resources["memory_mib"] != float64(8192) {
		t.Fatalf("resources: %+v", m.Resources)
	}
	if m.Autoscaling.MaxContainers != 1 || m.Autoscaling.KeepWarm != 30 || m.Autoscaling.MinContainers != 0 {
		t.Fatalf("autoscaling: %+v", m.Autoscaling)
	}
	if len(m.Secrets) != 1 || m.Secrets[0] != "VLLM_API_KEY" {
		t.Fatalf("secrets: %v", m.Secrets)
	}
	if len(m.Volumes) != 1 || m.Volumes[0].Volume != "hf" || m.Volumes[0].MountPath != "/models" {
		t.Fatalf("volumes: %+v", m.Volumes)
	}
}
