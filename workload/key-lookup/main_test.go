package main

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"
)

func TestSeededSelection(t *testing.T) {
	a, b := newCatalog(4096, 64, 1), newCatalog(4096, 64, 1)
	const n = 20000
	hits := 0
	for seq := uint64(0); seq < n; seq++ {
		key, hot := a.selectKey(seq)
		other, otherHot := b.selectKey(seq)
		if key != other || hot != otherHot || a.byKey[key] == nil || hot != (key < a.keys[a.hotKeys]) {
			t.Fatalf("unexpected selection at %d: %s (%t)", seq, key, hot)
		}
		if hot {
			hits++
		}
	}
	if hits < n*89/100 || hits > n*91/100 {
		t.Fatalf("unexpected hot share: %d/%d", hits, n)
	}
}

func TestHTTPUpdateAndLookup(t *testing.T) {
	catalog := newCatalog(100, 8, 42)
	mux := catalog.serve()
	key, _ := catalog.selectKey(19)
	call := func(method, path string, status int) []byte {
		t.Helper()
		w := httptest.NewRecorder()
		mux.ServeHTTP(w, httptest.NewRequest(method, path, nil))
		if w.Code != status {
			t.Fatalf("%s %s: got %d want %d", method, path, w.Code, status)
		}
		return w.Body.Bytes()
	}
	lookup := "/api/items?key=" + key
	call(http.MethodGet, "/api/items?key=missing", 404)
	call(http.MethodPost, "/api/step?seq=-1", 400)
	type result struct {
		Item    item
		Updated bool
	}
	var before, after, updated result
	for _, check := range []struct {
		method, path string
		dst          *result
	}{
		{http.MethodGet, lookup, &before}, {http.MethodPost, "/api/step?seq=19", &updated}, {http.MethodGet, lookup, &after},
	} {
		if err := json.Unmarshal(call(check.method, check.path, 200), check.dst); err != nil {
			t.Fatal(err)
		}
	}
	if before.Item.Key != key || !updated.Updated || after.Updated || after.Item != updated.Item ||
		after.Item.Revision != before.Item.Revision+1 || after.Item.Stock != (before.Item.Stock+1)%100 {
		t.Fatalf("unexpected read/update: before=%+v updated=%+v after=%+v", before, updated, after)
	}
}

func TestConcurrentUpdatesKeepEveryRevision(t *testing.T) {
	c := newCatalog(100, 8, 42)
	e := c.byKey[fmt.Sprintf("sku-%06d", 1)]
	const updates = 200
	var wg sync.WaitGroup
	for i := 0; i < updates; i++ {
		wg.Add(2)
		go func() { defer wg.Done(); e.use(true) }()
		go func() { defer wg.Done(); e.use(false) }()
	}
	wg.Wait()
	if got := e.use(false).Revision; got != 1+updates {
		t.Fatalf("got revision %d, want %d", got, 1+updates)
	}
}
