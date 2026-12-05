package fswalk

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func setup(t *testing.T) string {
	t.Helper()
	root := t.TempDir()
	must := func(err error) {
		t.Helper()
		if err != nil {
			t.Fatalf("夹具失败：%v", err)
		}
	}
	must(os.MkdirAll(filepath.Join(root, "big"), 0o755))
	must(os.MkdirAll(filepath.Join(root, "node_modules", "x"), 0o755))
	must(os.WriteFile(filepath.Join(root, "big", "a.bin"), make([]byte, 3000), 0o644))
	must(os.WriteFile(filepath.Join(root, "big", "b.bin"), make([]byte, 1000), 0o644))
	must(os.WriteFile(filepath.Join(root, "dup1.txt"), []byte(strings.Repeat("x", 2000)), 0o644))
	must(os.WriteFile(filepath.Join(root, "dup2.txt"), []byte(strings.Repeat("x", 2000)), 0o644))
	must(os.WriteFile(filepath.Join(root, "same-size-diff.txt"), []byte(strings.Repeat("y", 2000)), 0o644))
	must(os.WriteFile(filepath.Join(root, "tiny.txt"), []byte("hi"), 0o644))
	// 依赖目录里的文件不该被统计
	must(os.WriteFile(filepath.Join(root, "node_modules", "x", "dep.bin"), make([]byte, 5000), 0o644))
	return root
}

func TestScanOrdersAndLimits(t *testing.T) {
	root := setup(t)
	result, err := Scan(root, 0, 2)
	if err != nil {
		t.Fatalf("扫描失败：%v", err)
	}
	if len(result.Items) != 2 {
		t.Fatalf("limit=2 应返回 2 条，实际 %d", len(result.Items))
	}
	if result.Items[0].Bytes < result.Items[1].Bytes {
		t.Fatalf("应按大小倒序：%+v", result.Items)
	}
	if result.Items[0].Bytes != 3000 {
		t.Fatalf("最大文件应是依赖目录之外的 3000 字节那份（5000 的那份在 node_modules 里，已跳过），实际 %d", result.Items[0].Bytes)
	}
}

func TestScanRespectsSkipDirs(t *testing.T) {
	root := setup(t)
	result, err := Scan(root, 0, 100)
	if err != nil {
		t.Fatalf("扫描失败：%v", err)
	}
	for _, item := range result.Items {
		if strings.Contains(strings.ToLower(item.Path), "node_modules") {
			t.Fatalf("node_modules 应被跳过：%s", item.Path)
		}
	}
}

func TestScanMinBytes(t *testing.T) {
	root := setup(t)
	result, err := Scan(root, 2500, 100)
	if err != nil {
		t.Fatalf("扫描失败：%v", err)
	}
	if len(result.Items) != 1 || result.Items[0].Bytes != 3000 {
		t.Fatalf("只该剩 3000 字节那一份：%+v", result.Items)
	}
}

func TestScanCountsDirsAndBytes(t *testing.T) {
	root := setup(t)
	result, err := Scan(root, 0, 100)
	if err != nil {
		t.Fatalf("扫描失败：%v", err)
	}
	if result.Dirs < 2 {
		t.Fatalf("应至少数到 big 与根目录：%d", result.Dirs)
	}
	if result.Bytes < 9000 {
		t.Fatalf("命中的字节合计偏小：%d", result.Bytes)
	}
}
