// Package pysdk embeds the Python SDK so the worker can mount it into containers at
// /opt/tensorbase/python (the container runtime is tensorbase/_runner.py).
package pysdk

import (
	"embed"
	"io/fs"
	"os"
	"path/filepath"
)

//go:embed tensorbase/*.py
var files embed.FS

// WriteTo writes the package to dir/tensorbase (replacing what is there).
func WriteTo(dir string) error {
	dst := filepath.Join(dir, "tensorbase")
	if err := os.MkdirAll(dst, 0o755); err != nil {
		return err
	}
	return fs.WalkDir(files, "tensorbase", func(path string, d fs.DirEntry, err error) error {
		if err != nil || d.IsDir() {
			return err
		}
		b, err := files.ReadFile(path)
		if err != nil {
			return err
		}
		return os.WriteFile(filepath.Join(dir, filepath.FromSlash(path)), b, 0o644)
	})
}
