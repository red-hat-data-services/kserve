//go:build distro

/*
Copyright 2026 The KServe Authors.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package llmisvc

import (
	"testing"
	"time"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"knative.dev/pkg/network"
	igwapi "sigs.k8s.io/gateway-api-inference-extension/api/v1"

	"github.com/kserve/kserve/pkg/apis/serving/v1alpha2"
)

func newTestSchedulerLLMInferenceService() *v1alpha2.LLMInferenceService {
	return &v1alpha2.LLMInferenceService{
		ObjectMeta: metav1.ObjectMeta{Name: "qwen", Namespace: "prod"},
		Spec: v1alpha2.LLMInferenceServiceSpec{
			Router: &v1alpha2.RouterSpec{
				Scheduler: &v1alpha2.SchedulerSpec{},
			},
		},
	}
}

func TestSchedulerDestinationRuleAppliesOutlierDetection(t *testing.T) {
	dr, err := (&LLMISVCReconciler{}).expectedIstioDestinationRuleForScheduler(t.Context(), newTestSchedulerLLMInferenceService())
	if err != nil {
		t.Fatalf("expectedIstioDestinationRuleForScheduler() error = %v", err)
	}

	outlierDetection := dr.Spec.GetTrafficPolicy().GetOutlierDetection()
	if outlierDetection == nil {
		t.Fatal("scheduler DestinationRule must configure outlier detection, otherwise a terminated EPP endpoint keeps receiving ext_proc calls")
	}
	if !outlierDetection.GetSplitExternalLocalOriginErrors() {
		t.Error("splitExternalLocalOriginErrors must be true so connection failures are counted as local-origin")
	}
	if got := outlierDetection.GetConsecutiveLocalOriginFailures().GetValue(); got != 1 {
		t.Errorf("consecutiveLocalOriginFailures = %d, want 1", got)
	}
	if got := outlierDetection.GetConsecutive_5XxErrors().GetValue(); got != 5 {
		t.Errorf("consecutive5xxErrors = %d, want 5", got)
	}
	if got := outlierDetection.GetInterval().AsDuration(); got != 5*time.Second {
		t.Errorf("interval = %v, want 5s", got)
	}
	if got := outlierDetection.GetBaseEjectionTime().AsDuration(); got != 10*time.Second {
		t.Errorf("baseEjectionTime = %v, want 10s", got)
	}
	// No pool configured → schedulerFailOpen falls back to FailOpen.
	if got := outlierDetection.GetMaxEjectionPercent(); got != 100 {
		t.Errorf("maxEjectionPercent = %d, want 100 (FailOpen pool)", got)
	}
	if want := network.GetServiceHostname("qwen-epp-service", "prod"); dr.Spec.GetHost() != want {
		t.Errorf("host = %q, want %q", dr.Spec.GetHost(), want)
	}
}

func schedulerLLMISVCWithInlinePool(mode igwapi.EndpointPickerFailureMode) *v1alpha2.LLMInferenceService {
	llmSvc := newTestSchedulerLLMInferenceService()
	llmSvc.Spec.Router.Scheduler.Pool = &v1alpha2.InferencePoolSpec{
		Spec: &igwapi.InferencePoolSpec{
			EndpointPickerRef: &igwapi.EndpointPickerRef{FailureMode: mode},
		},
	}
	return llmSvc
}

func referencedPoolWithFailureMode(mode igwapi.EndpointPickerFailureMode) *igwapi.InferencePool {
	return &igwapi.InferencePool{
		Spec: igwapi.InferencePoolSpec{
			EndpointPickerRef: &igwapi.EndpointPickerRef{FailureMode: mode},
		},
	}
}

func TestSchedulerFailOpen(t *testing.T) {
	cases := []struct {
		name            string
		llmSvc          *v1alpha2.LLMInferenceService
		pool            *igwapi.InferencePool
		want            bool
		wantMaxEjection int32
	}{
		{"no pool defaults to FailOpen", newTestSchedulerLLMInferenceService(), nil, true, 100},
		{"inline FailOpen", schedulerLLMISVCWithInlinePool(igwapi.EndpointPickerFailOpen), nil, true, 100},
		{"inline FailClose", schedulerLLMISVCWithInlinePool(igwapi.EndpointPickerFailClose), nil, false, 50},
		{"referenced FailOpen", newTestSchedulerLLMInferenceService(), referencedPoolWithFailureMode(igwapi.EndpointPickerFailOpen), true, 0},
		{"referenced FailClose", newTestSchedulerLLMInferenceService(), referencedPoolWithFailureMode(igwapi.EndpointPickerFailClose), false, 0},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := schedulerFailOpen(tc.llmSvc, tc.pool); got != tc.want {
				t.Errorf("schedulerFailOpen = %v, want %v", got, tc.want)
			}
			if tc.pool == nil {
				dr, err := (&LLMISVCReconciler{}).expectedIstioDestinationRuleForScheduler(t.Context(), tc.llmSvc)
				if err != nil {
					t.Fatalf("expectedIstioDestinationRuleForScheduler() error = %v", err)
				}
				if got := dr.Spec.GetTrafficPolicy().GetOutlierDetection().GetMaxEjectionPercent(); got != tc.wantMaxEjection {
					t.Errorf("maxEjectionPercent = %d, want %d", got, tc.wantMaxEjection)
				}
			}
		})
	}
}
