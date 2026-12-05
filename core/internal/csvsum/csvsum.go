// Package csvsum 流式汇总 CSV，返回与 Python 工具同一套字段。
//
// 为什么单独用 Go 写这一小块：CSV 汇总是一次「读全表、只回聚合」的
// 确定性计算，和模型的概率推理没有关系。这类活放在 Python 里，成本是
// 逐行建 dict 对象 + 全表读进内存；放在 Go 里是顺序读 + 定长累加，
// 内存只和列数有关，跟行数无关。
//
// 结果必须和 Python 路径**同口径**：字段名、取整位数、负数行上限、
// 分组上限都一样，否则模型会看到两种格式的同一份数据。
package csvsum

import (
	"bufio"
	"encoding/csv"
	"errors"
	"io"
	"math"
	"os"
	"sort"
	"strconv"
	"strings"
)

// Stats 与 Python 的 numeric[列] 一致。
type Stats struct {
	Sum   float64 `json:"sum"`
	Min   float64 `json:"min"`
	Max   float64 `json:"max"`
	Mean  float64 `json:"mean"`
	Count int     `json:"count"`
}

// Report 与 Python 返回的 report 一致；group 相关字段为空时不出现。
type Report struct {
	Path         string                       `json:"path"`
	Columns      []string                     `json:"columns"`
	Rows         int                          `json:"rows"`
	Numeric      map[string]Stats             `json:"numeric"`
	NegativeRows []map[string]any             `json:"negative_rows"`
	Truncated    bool                         `json:"truncated"`
	GroupBy      string                       `json:"group_by,omitempty"`
	Groups       map[string]map[string]float64 `json:"groups,omitempty"`
}

const (
	defaultSample   = 10000
	maxNegativeRows = 20
	maxGroups       = 200
	roundDigits     = 6
)

func round6(v float64) float64 {
	pow := math.Pow(10, roundDigits)
	return math.Round(v*pow) / pow
}

// Summary 读 path 并汇总。sample 只用于判断「哪几列是数值列」，
// 与 Python 一致：抽样里的非空单元格全部可解析才算数值列。
func Summary(path, groupBy string, sample int) (*Report, error) {
	if sample <= 0 {
		sample = defaultSample
	}
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()

	reader := csv.NewReader(bufio.NewReaderSize(f, 1<<20))
	reader.FieldsPerRecord = -1 // 列数不齐时不要整份失败，交给下面按表头取值
	reader.LazyQuotes = true

	header, err := reader.Read()
	if err == io.EOF {
		return nil, errors.New("CSV 为空或编码无法识别。")
	}
	if err != nil {
		return nil, err
	}
	if len(header) > 0 {
		header[0] = strings.TrimPrefix(header[0], "\ufeff")
	}
	for i := range header {
		header[i] = strings.TrimSpace(header[i])
	}
	if len(header) == 0 {
		return nil, errors.New("CSV 没有表头。")
	}

	numeric := make(map[string]bool, len(header))
	nonEmpty := make(map[string]int, len(header))
	parsed := make(map[string]int, len(header))
	rows := 0

	// 第一遍按抽样决定数值列，同时把抽样行留着重扫，避免把全表读进内存。
	sampleRows := 0
	for sampleRows < sample {
		record, err := reader.Read()
		if err == io.EOF {
			break
		}
		if err != nil {
			return nil, err
		}
		sampleRows++
		for i, name := range header {
			if i >= len(record) {
				continue
			}
			cell := strings.TrimSpace(record[i])
			if cell == "" {
				continue
			}
			nonEmpty[name]++
			if _, err := strconv.ParseFloat(cell, 64); err == nil {
				parsed[name]++
			}
		}
	}
	for _, name := range header {
		numeric[name] = nonEmpty[name] > 0 && parsed[name] == nonEmpty[name]
	}

	if sampleRows == 0 {
		return &Report{Path: path, Columns: header, Rows: 0,
			Numeric: map[string]Stats{}, NegativeRows: []map[string]any{}}, nil
	}
	if _, err := f.Seek(0, io.SeekStart); err != nil {
		return nil, err
	}
	reader = csv.NewReader(bufio.NewReaderSize(f, 1<<20))
	reader.FieldsPerRecord = -1
	reader.LazyQuotes = true
	if _, err := reader.Read(); err != nil { // 跳过表头
		return nil, err
	}

	sums := make(map[string]float64, len(header))
	mins := make(map[string]float64, len(header))
	maxs := make(map[string]float64, len(header))
	counts := make(map[string]int, len(header))
	negatives := make([]map[string]any, 0, maxNegativeRows)
	groups := make(map[string]map[string]float64)
	groupOrder := make([]string, 0, maxGroups)

	for {
		record, err := reader.Read()
		if err == io.EOF {
			break
		}
		if err != nil {
			return nil, err
		}
		rows++
		values := make(map[string]float64, len(header))
		for i, name := range header {
			if i >= len(record) || !numeric[name] {
				continue
			}
			cell := strings.TrimSpace(record[i])
			if cell == "" {
				continue
			}
			v, err := strconv.ParseFloat(cell, 64)
			if err != nil {
				continue
			}
			values[name] = v
			cur, seen := counts[name]
			if !seen {
				mins[name], maxs[name] = v, v
			} else {
				if v < mins[name] {
					mins[name] = v
				}
				if v > maxs[name] {
					maxs[name] = v
				}
			}
			_ = cur
			counts[name]++
			sums[name] += v
		}
		if len(negatives) < maxNegativeRows {
			for _, v := range values {
				if v < 0 {
					row := make(map[string]any, len(header)+1)
					row["line"] = rows + 1
					for i, name := range header {
						if i < len(record) {
							row[name] = record[i]
						} else {
							row[name] = ""
						}
					}
					negatives = append(negatives, row)
					break
				}
			}
		}
		if groupBy != "" {
			idx := -1
			for i, name := range header {
				if name == groupBy {
					idx = i
					break
				}
			}
			key := ""
			if idx >= 0 && idx < len(record) {
				key = record[idx]
			}
			bucket, ok := groups[key]
			if !ok {
				if len(groupOrder) >= maxGroups {
					bucket = nil
				} else {
					bucket = make(map[string]float64, len(values))
					groups[key] = bucket
					groupOrder = append(groupOrder, key)
				}
			}
			for name, v := range values {
				if bucket != nil {
					bucket[name] += v
				}
			}
		}
	}

	report := &Report{Path: path, Columns: header, Rows: rows,
		Numeric: make(map[string]Stats, len(sums)), NegativeRows: negatives}
	for name, total := range sums {
		count := counts[name]
		if count == 0 {
			continue
		}
		report.Numeric[name] = Stats{
			Sum: round6(total), Min: mins[name], Max: maxs[name],
			Mean: round6(total / float64(count)), Count: count,
		}
	}
	if groupBy != "" {
		if !contains(header, groupBy) {
			return nil, errors.New("group_by 不在 CSV 列中：" + strings.Join(header, "、"))
		}
		report.GroupBy = groupBy
		out := make(map[string]map[string]float64, len(groups))
		for key, bucket := range groups {
			rounded := make(map[string]float64, len(bucket))
			for name, v := range bucket {
				rounded[name] = round6(v)
			}
			out[key] = rounded
		}
		report.Groups = out
	}
	return report, nil
}

func contains(list []string, want string) bool {
	for _, item := range list {
		if item == want {
			return true
		}
	}
	return false
}

// SortedColumnNames 只在测试和排错时用：map 遍历顺序不稳定，比对前先排序。
func SortedColumnNames(stats map[string]Stats) []string {
	names := make([]string, 0, len(stats))
	for name := range stats {
		names = append(names, name)
	}
	sort.Strings(names)
	return names
}
