package csvsum

import (
	"os"
	"path/filepath"
	"testing"
)

func write(t *testing.T, body string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "t.csv")
	if err := os.WriteFile(path, []byte(body), 0o644); err != nil {
		t.Fatalf("写夹具失败：%v", err)
	}
	return path
}

func TestSummaryBasic(t *testing.T) {
	path := write(t, "order,warehouse,ordered,shipped\nA1,北,10,7\nA2,北,5,5\nA3,南,20,3\n")
	report, err := Summary(path, "warehouse", 0)
	if err != nil {
		t.Fatalf("汇总失败：%v", err)
	}
	if report.Rows != 3 {
		t.Fatalf("行数应为 3，实际 %d", report.Rows)
	}
	if got := len(report.Numeric); got != 2 {
		t.Fatalf("数值列应为 2，实际 %d", got)
	}
	ordered := report.Numeric["ordered"]
	if ordered.Sum != 35 || ordered.Min != 5 || ordered.Max != 20 || ordered.Count != 3 {
		t.Fatalf("ordered 统计不对：%+v", ordered)
	}
	if report.Numeric["shipped"].Sum != 15 {
		t.Fatalf("shipped 合计不对：%+v", report.Numeric["shipped"])
	}
	if report.Groups["北"]["ordered"] != 15 || report.Groups["南"]["ordered"] != 20 {
		t.Fatalf("分组结果不对：%+v", report.Groups)
	}
}

func TestNonNumericColumnExcluded(t *testing.T) {
	// order 列混了一行非数字：整列不该被当成数值列。
	path := write(t, "order,qty\nA1,2\nN/A,3\n")
	report, err := Summary(path, "", 0)
	if err != nil {
		t.Fatalf("汇总失败：%v", err)
	}
	if _, ok := report.Numeric["order"]; ok {
		t.Fatalf("order 不该被当成数值列：%+v", report.Numeric)
	}
	if report.Numeric["qty"].Sum != 5 {
		t.Fatalf("qty 合计不对：%+v", report.Numeric)
	}
}

func TestNegativeRowsCapped(t *testing.T) {
	body := "day,qty\n"
	for i := 0; i < 30; i++ {
		body += "1,-1\n"
	}
	report, err := Summary(write(t, body), "", 0)
	if err != nil {
		t.Fatalf("汇总失败：%v", err)
	}
	if len(report.NegativeRows) != maxNegativeRows {
		t.Fatalf("负数行上限应为 %d，实际 %d", maxNegativeRows, len(report.NegativeRows))
	}
	if report.NegativeRows[0]["line"] != 2 {
		t.Fatalf("第一条负数行应是第 2 行：%+v", report.NegativeRows[0])
	}
}

func TestQuotedAndBOM(t *testing.T) {
	path := write(t, "\ufeffname,note,qty\n\"甲,乙\",\"含 \"\"引号\"\"\",4\n")
	report, err := Summary(path, "", 0)
	if err != nil {
		t.Fatalf("汇总失败：%v", err)
	}
	if report.Columns[0] != "name" {
		t.Fatalf("BOM 没被去掉：%q", report.Columns[0])
	}
	if report.Rows != 1 || report.Numeric["qty"].Sum != 4 {
		t.Fatalf("引号字段解析不对：%+v", report)
	}
}

func TestGroupByUnknownColumn(t *testing.T) {
	path := write(t, "a,b\n1,2\n")
	if _, err := Summary(path, "nope", 0); err == nil {
		t.Fatal("group_by 不存在时应当报错")
	}
}

func TestLargeFileStreaming(t *testing.T) {
	// 20 万行：只要内存不随行数线性涨，这个用例就会很快且稳定通过。
	path := filepath.Join(t.TempDir(), "big.csv")
	f, err := os.Create(path)
	if err != nil {
		t.Fatalf("建文件失败：%v", err)
	}
	f.WriteString("id,wh,qty\n")
	for i := 0; i < 200000; i++ {
		f.WriteString("A,")
		if i%2 == 0 {
			f.WriteString("北,2\n")
		} else {
			f.WriteString("南,3\n")
		}
	}
	f.Close()
	report, err := Summary(path, "wh", 0)
	if err != nil {
		t.Fatalf("汇总失败：%v", err)
	}
	if report.Rows != 200000 {
		t.Fatalf("行数应为 200000，实际 %d", report.Rows)
	}
	if report.Numeric["qty"].Sum != 500000 {
		t.Fatalf("合计不对：%+v", report.Numeric["qty"])
	}
	if report.Truncated {
		t.Fatal("流式汇总不该标成截断")
	}
}
