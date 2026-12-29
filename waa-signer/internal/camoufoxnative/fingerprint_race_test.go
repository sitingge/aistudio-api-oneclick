package camoufoxnative

import (
	"path/filepath"
	"sync"
	"testing"
)

func TestAccountProfileAndRhythmConcurrentAccess(t *testing.T) {
	storagePath := filepath.Join(t.TempDir(), "acc_test", "storage-state.json")
	opts := Options{
		StorageStatePath: storagePath,
		Locale:           "en-US",
		Timezone:         "America/Los_Angeles",
	}

	const workers = 12
	var wg sync.WaitGroup
	errCh := make(chan error, workers*3)
	for i := range workers {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			localOpts := opts
			if idx%2 == 1 {
				localOpts.Locale = "zh-CN"
			}
			if _, err := AccountFingerprint(localOpts); err != nil {
				errCh <- err
				return
			}
			if _, err := AccountProfileConfig(localOpts); err != nil {
				errCh <- err
				return
			}
			if _, err := AccountRhythm(localOpts); err != nil {
				errCh <- err
				return
			}
		}(i)
	}
	wg.Wait()
	close(errCh)

	for err := range errCh {
		t.Fatalf("concurrent fingerprint/profile/rhythm access failed: %v", err)
	}
}
