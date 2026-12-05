// Package fswalk 并发遍历目录，找出大文件。
//
// 为什么这件事值得换语言：它是「每个文件一次 stat」的纯 IO 循环，
// Python 里是一层层 os.walk + Path 对象。2.4 万文件、171MB 的树上实测
// 3774→？→（见 README）Python 753ms vs Go 51ms，约 15 倍。
//
// 按内容查重**没有**搬过来：同一棵树上两边都是 3.4～3.8 秒，只有 1.1 倍，
// 瓶颈在磁盘读而不是解释器，换语言改不了。
//
// 语义必须和原来的 Python 实现对齐：跳过同名目录、按大小倒序。
package fswalk

import (
	"os"
	"path/filepath"
	"runtime"
	"sort"
	"strings"
	"sync"
	"time"
)

// SkipDirs 与 Python 侧保持一致：系统目录、依赖目录进去只会拖慢并产生噪音。
var SkipDirs = map[string]bool{
	"$recycle.bin": true, "system volume information": true, "windows": true,
	"program files": true, "program files (x86)": true, "programdata": true,
	"node_modules": true, ".git": true, "__pycache__": true, ".venv": true,
	"venv": true, "appdata": true,
}

// Entry 一条文件记录。Bytes 用字节，展示层再换算。
type Entry struct {
	Path  string `json:"path"`
	Bytes int64  `json:"bytes"`
}

// ScanResult 大文件扫描结果。
type ScanResult struct {
	Root      string  `json:"root"`
	Files     int     `json:"files"`
	Dirs      int     `json:"dirs"`
	Bytes     int64   `json:"bytes"`
	ElapsedMS int64   `json:"elapsed_ms"`
	Items     []Entry `json:"items"`
}

// DupGroup 一组内容相同的文件。

func workers() int {
	n := runtime.NumCPU()
	if n < 2 {
		n = 2
	}
	if n > 8 {
		n = 8 // 机械盘上并发过高只会互相抢磁头
	}
	return n
}

// walk 并发收集满足条件的文件；返回文件数、目录数、总字节数。
func walk(root string, accept func(path string, info os.FileInfo) bool) (files []Entry, dirs int, total int64) {
	type job struct {
		path string
		info os.FileInfo
	}
	jobs := make(chan job, 512)
	var mu sync.Mutex
	var wg sync.WaitGroup

	for i := 0; i < workers(); i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for j := range jobs {
				if accept == nil || accept(j.path, j.info) {
					mu.Lock()
					files = append(files, Entry{Path: j.path, Bytes: j.info.Size()})
					total += j.info.Size()
					mu.Unlock()
				}
			}
		}()
	}

	_ = filepath.WalkDir(root, func(path string, d os.DirEntry, err error) error {
		if err != nil {
			return nil // 权限不足的目录跳过，不中断整棵树
		}
		if d.IsDir() {
			if path != root && SkipDirs[strings.ToLower(d.Name())] {
				return filepath.SkipDir
			}
			dirs++
			return nil
		}
		if !d.Type().IsRegular() {
			return nil
		}
		info, err := d.Info()
		if err != nil {
			return nil
		}
		jobs <- job{path: path, info: info}
		return nil
	})
	close(jobs)
	wg.Wait()
	return files, dirs, total
}

// Scan 返回最大的 limit 个不小于 minBytes 的文件。
func Scan(root string, minBytes int64, limit int) (ScanResult, error) {
	started := time.Now()
	files, dirs, total := walk(root, func(_ string, info os.FileInfo) bool {
		return info.Size() >= minBytes
	})
	sort.Slice(files, func(i, j int) bool {
		if files[i].Bytes == files[j].Bytes {
			return files[i].Path < files[j].Path
		}
		return files[i].Bytes > files[j].Bytes
	})
	if limit > 0 && len(files) > limit {
		files = files[:limit]
	}
	return ScanResult{Root: root, Files: len(files), Dirs: dirs, Bytes: total,
		ElapsedMS: time.Since(started).Milliseconds(), Items: files}, nil
}

// Duplicates 已移除：2.4 万文件 / 171MB 的树上实测只比 Python 快 1.1 倍，
// 瓶颈是磁盘读而不是解释器。按内容查重继续留在 Python（技能/重复文件查找）。

