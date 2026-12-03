// In-memory catalog workload with seeded key selection, JSON lookups and sparse stock updates.
package main

import (
	"encoding/json"
	"fmt"
	"log"
	"net/http"
	"os"
	"strconv"
	"sync"
	"time"
)

const version = "catalog-v1"

type item struct {
	Key        string `json:"key"`
	Category   string `json:"category"`
	PriceCents uint64 `json:"price_cents"`
	Stock      uint64 `json:"stock"`
	Revision   uint64 `json:"revision"`
}

type entry struct {
	mu  sync.RWMutex
	raw []byte // Immutable once published; an update replaces the slice.
}

func (e *entry) use(update bool) item {
	if update {
		e.mu.Lock()
		defer e.mu.Unlock()
		value := decode(e.raw)
		value.Stock = (value.Stock + 1) % 100
		value.Revision++
		e.raw, _ = json.Marshal(value) // A fixed struct with only strings and integers.
		return value
	}
	e.mu.RLock()
	raw := e.raw
	e.mu.RUnlock()
	return decode(raw)
}

func decode(raw []byte) item {
	var value item
	if err := json.Unmarshal(raw, &value); err != nil {
		panic(err) // Only the fixture and updates above can create records.
	}
	return value
}

type catalog struct {
	byKey   map[string]*entry
	keys    []string
	seed    uint64
	hotKeys int
}

func mix(x uint64) uint64 {
	x += 0x9e3779b97f4a7c15
	x = (x ^ (x >> 30)) * 0xbf58476d1ce4e5b9
	x = (x ^ (x >> 27)) * 0x94d049bb133111eb
	return x ^ (x >> 31)
}

func newCatalog(records, hotKeys int, seed uint64) *catalog {
	c := &catalog{byKey: make(map[string]*entry, records), keys: make([]string, records), seed: seed, hotKeys: hotKeys}
	for i := range c.keys {
		key := fmt.Sprintf("sku-%06d", i)
		x := mix(seed ^ uint64(i))
		value := item{key, fmt.Sprintf("category-%02d", x%32), 100 + (x>>8)%20000, (x >> 24) % 100, 1}
		raw, _ := json.Marshal(value)
		c.keys[i], c.byKey[key] = key, &entry{raw: raw}
	}
	return c
}

func (c *catalog) selectKey(seq uint64) (string, bool) {
	source := mix(c.seed ^ seq)
	selection := mix(source ^ 0x59c75f6edb50822d)
	if source%100 < 90 {
		return c.keys[selection%uint64(c.hotKeys)], true
	}
	return c.keys[c.hotKeys+int(selection%uint64(len(c.keys)-c.hotKeys))], false
}

func reply(w http.ResponseWriter, status int, value any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(value)
}

func (c *catalog) serve() *http.ServeMux {
	mux := http.NewServeMux()
	mux.HandleFunc("/healthz", func(w http.ResponseWriter, _ *http.Request) {
		reply(w, http.StatusOK, map[string]any{"ok": true, "version": version})
	})
	mux.HandleFunc("/dataset/status", func(w http.ResponseWriter, _ *http.Request) {
		reply(w, http.StatusOK, map[string]any{
			"loaded": true, "version": version, "records": len(c.keys), "hot_keys": c.hotKeys, "seed": c.seed,
		})
	})
	readKey := func(w http.ResponseWriter, key string, update, hot bool) {
		e, ok := c.byKey[key]
		if !ok {
			reply(w, http.StatusNotFound, map[string]any{"ok": false, "error": "unknown key"})
			return
		}
		value := e.use(update)
		reply(w, http.StatusOK, map[string]any{
			"ok": true, "item": value, "available": value.Stock > 0, "updated": update, "hot_key": hot,
		})
	}
	mux.HandleFunc("GET /api/items", func(w http.ResponseWriter, r *http.Request) {
		key := r.URL.Query().Get("key")
		readKey(w, key, false, key < c.keys[c.hotKeys])
	})
	mux.HandleFunc("POST /api/step", func(w http.ResponseWriter, r *http.Request) {
		seq, err := strconv.ParseUint(r.URL.Query().Get("seq"), 10, 64)
		if err != nil {
			reply(w, http.StatusBadRequest, map[string]any{"ok": false, "error": "invalid sequence"})
			return
		}
		key, hot := c.selectKey(seq)
		readKey(w, key, seq%20 == 19, hot)
	})
	return mux
}

func number(name string, fallback uint64) uint64 {
	if raw := os.Getenv(name); raw != "" {
		value, err := strconv.ParseUint(raw, 10, 64)
		if err != nil {
			log.Fatalf("invalid %s", name)
		}
		return value
	}
	return fallback
}

func main() {
	records, hotKeys := number("CATALOG_RECORDS", 65536), number("CATALOG_HOT_KEYS", 1024)
	if records > 1000000 || hotKeys < 1 || hotKeys >= records {
		log.Fatal("require 1 <= CATALOG_HOT_KEYS < CATALOG_RECORDS <= 1000000")
	}
	catalog := newCatalog(int(records), int(hotKeys), number("CATALOG_SEED", 1))
	server := &http.Server{
		Addr: fmt.Sprintf(":%d", number("PORT", 8080)), Handler: catalog.serve(), ReadHeaderTimeout: 5 * time.Second,
	}
	log.Fatal(server.ListenAndServe())
}
