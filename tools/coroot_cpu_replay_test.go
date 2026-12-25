
package auditor

import (
	"bufio"
	"encoding/json"
	"os"
	"testing"
	"time"

	"github.com/coroot/coroot/model"
	"github.com/coroot/coroot/timeseries"
)

// This test lives in the upstream auditor package when built by the replay
// harness. It calls the released CPU auditor and check evaluator unchanged.
type birdReplayInput struct {
	ID        string   `json:"id"`
	Node      float32  `json:"node_pct"`
	NodeCores float32  `json:"node_cores"`
	Usage     float32  `json:"container_cores"`
	Limit     *float32 `json:"limit_cores"`
	Delay     *float32 `json:"delay"`
	Throttle  *float32 `json:"throttle"`
}

type birdReplayResult struct {
	ID                 string             `json:"id"`
	Checks             []*model.Check     `json:"checks"`
	Thresholds         map[string]float32 `json:"thresholds"`
	NodeWarning        bool               `json:"node_warning"`
	ContainerWarning   bool               `json:"container_warning"`
	CPUInspectionNs    int64              `json:"cpu_inspection_ns"`
}

func birdReplaySeries(value *float32) *timeseries.TimeSeries {
	if value == nil {
		return timeseries.NewWithData(1, 1, []float32{timeseries.NaN})
	}
	return timeseries.NewWithData(1, 1, []float32{*value})
}

func TestBirdCPUReplay(t *testing.T) {
	input := os.Getenv("BIRD_COROOT_INPUT")
	output := os.Getenv("BIRD_COROOT_OUTPUT")
	if input == "" || output == "" {
		t.Skip("set BIRD_COROOT_INPUT and BIRD_COROOT_OUTPUT")
	}
	in, err := os.Open(input)
	if err != nil {
		t.Fatal(err)
	}
	defer in.Close()
	out, err := os.Create(output)
	if err != nil {
		t.Fatal(err)
	}
	defer out.Close()
	scanner := bufio.NewScanner(in)
	encoder := json.NewEncoder(out)
	for scanner.Scan() {
		var row birdReplayInput
		if err := json.Unmarshal(scanner.Bytes(), &row); err != nil {
			t.Fatal(err)
		}
		node := &model.Node{
			CpuUsagePercent: birdReplaySeries(&row.Node),
			CpuCapacity: birdReplaySeries(&row.NodeCores),
		}
		node.Name.Update(node.CpuUsagePercent, "observed-node")
		container := &model.Container{
			Name: "observed-cgroup",
			CpuUsage: birdReplaySeries(&row.Usage),
			CpuLimit: birdReplaySeries(row.Limit),
			CpuDelay: birdReplaySeries(row.Delay),
			ThrottledTime: birdReplaySeries(row.Throttle),
		}
		app := &model.Application{
			Instances: []*model.Instance{{Name: "incident", Node: node,
				Containers: map[string]*model.Container{"observed-cgroup": container}}},
		}
		a := &appAuditor{w: model.NewWorld(1, 1, 1, 1), app: app, detailed: true}
		start := time.Now()
		a.cpu(nodeConsumersByNode{})
		for _, check := range a.reports[0].Checks {
			check.Calc()
		}
		result := birdReplayResult{
			ID: row.ID, Checks: a.reports[0].Checks,
			Thresholds: map[string]float32{"node_pct": model.Checks.CPUNode.DefaultThreshold,
				"container_limit_pct": model.Checks.CPUContainer.DefaultThreshold},
			CPUInspectionNs: time.Since(start).Nanoseconds(),
		}
		for _, check := range result.Checks {
			if check.Id == model.Checks.CPUNode.Id {
				result.NodeWarning = check.Status > model.OK
			}
			if check.Id == model.Checks.CPUContainer.Id {
				result.ContainerWarning = check.Status > model.OK
			}
		}
		if err := encoder.Encode(result); err != nil {
			t.Fatal(err)
		}
	}
	if err := scanner.Err(); err != nil {
		t.Fatal(err)
	}
}
