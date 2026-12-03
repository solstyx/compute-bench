// Reference workload: retained, fully written heap data and deterministic work.
package main

import (
	"encoding/json"
	"fmt"
	"hash/crc32"
	"log"
	"math"
	"net/http"
	"os"
	"runtime"
	"strconv"
	"sync"
	"sync/atomic"
	"time"
)

var chunks [][]byte
var mu sync.RWMutex
var preparing, loaded bool
var allocated int64
var checksum uint32
var workCount, coldCount atomic.Uint64
var total = envInt("DATA_BYTES", 64*1024*1024)
var seed = uint64(envInt("DATA_SEED", 1))
var iterations = envInt("WORK_ITERATIONS", 2048)
var pattern = env("DATA_PATTERN", "template")
var hotPercent = envInt("HOT_PERCENT", 65)
var hotTouches = envInt("HOT_PAGES_PER_REQUEST", 16)
var coldTouches = envInt("COLD_PAGES_PER_REQUEST", 32)
var lastAccess []atomic.Int64
var loadedAt int64
var hotPageCount, coldPageCount atomic.Uint64
var template = []byte("compute-bench-reference-data-0123456789abcdef")

func env(key, fallback string) string {
	if value := os.Getenv(key); value != "" {
		return value
	}
	return fallback
}
func envInt(key string, fallback int64) int64 {
	n, err := strconv.ParseInt(env(key, strconv.FormatInt(fallback, 10)), 10, 64)
	if err != nil || n < 0 {
		log.Fatalf("invalid %s", key)
	}
	return n
}
func random(x uint64) uint64 { x ^= x << 13; x ^= x >> 7; x ^= x << 17; return x }

// SplitMix64 finalizer: consecutive counters must avalanche before probability tests.
func mix(x uint64) uint64 {
	x += 0x9e3779b97f4a7c15
	x = (x ^ (x >> 30)) * 0xbf58476d1ce4e5b9
	x = (x ^ (x >> 27)) * 0x94d049bb133111eb
	return x ^ (x >> 31)
}
func accessPage(page uint64, hash uint64) uint64 {
	offset := page * 4096
	data := chunks[offset/(8*1024*1024)]
	value := data[offset%(8*1024*1024)]
	lastAccess[page].Store(time.Now().UnixNano())
	return hash ^ uint64(value)
}
func reply(w http.ResponseWriter, code int, value any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(value)
}
func allocate() {
	lastAccess = make([]atomic.Int64, (total+4095)/4096)
	crc := crc32.NewIEEE()
	rng := seed
	if rng == 0 {
		rng = 1
	}
	for offset := int64(0); offset < total; {
		n := int64(8 * 1024 * 1024)
		if total-offset < n {
			n = total - offset
		}
		data := make([]byte, int(n))
		for i := range data {
			switch pattern {
			case "zero":
				if (offset+int64(i))%4096 == 0 {
					data[i] = 1
				} else {
					data[i] = 0
				}
			case "records":
				absolute := uint64(offset + int64(i))
				if absolute%256 < 128 {
					data[i] = template[absolute%uint64(len(template))]
				} else {
					data[i] = byte(mix(seed^(absolute/8)) >> ((absolute % 8) * 8))
				}
			case "random":
				rng = random(rng)
				data[i] = byte(rng)
			default:
				data[i] = template[(offset+int64(i))%int64(len(template))]
			}
		}
		_, _ = crc.Write(data)
		mu.Lock()
		chunks = append(chunks, data)
		allocated += n
		mu.Unlock()
		offset += n
	}
	mu.Lock()
	loadedAt = time.Now().UnixNano()
	for i := range lastAccess {
		lastAccess[i].Store(loadedAt)
	}
	checksum = crc.Sum32()
	loaded = true
	preparing = false
	mu.Unlock()
}
func reread(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		reply(w, http.StatusMethodNotAllowed, map[string]any{"ok": false})
		return
	}
	mu.RLock()
	defer mu.RUnlock()
	if !loaded {
		reply(w, http.StatusConflict, map[string]any{"ok": false})
		return
	}
	crc := crc32.NewIEEE()
	var bytesRead int64
	for _, chunk := range chunks {
		n, _ := crc.Write(chunk)
		bytesRead += int64(n)
	}
	ok := bytesRead == total && crc.Sum32() == checksum
	status := http.StatusOK
	if !ok {
		status = http.StatusConflict
	}
	reply(w, status, map[string]any{"ok": ok, "bytes_read": bytesRead, "initial_crc32": checksum, "reread_crc32": crc.Sum32()})
}

func main() {
	if total <= 0 || (pattern != "template" && pattern != "zero" && pattern != "random" && pattern != "records") {
		log.Fatal("invalid workload data configuration")
	}
	if hotPercent < 0 || hotPercent > 100 || hotTouches > 1024 || coldTouches > 1024 {
		log.Fatal("invalid access configuration")
	}
	http.HandleFunc("/cold/reread", reread)
	http.HandleFunc("/health", func(w http.ResponseWriter, r *http.Request) {
		reply(w, 200, map[string]any{"ok": true, "implementation": "go", "version": "2"})
	})
	http.HandleFunc("/cold/allocate", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "POST" {
			reply(w, 405, map[string]any{"ok": false})
			return
		}
		mu.Lock()
		if preparing || loaded {
			mu.Unlock()
			reply(w, 409, map[string]any{"accepted": false})
			return
		}
		preparing = true
		mu.Unlock()
		go allocate()
		reply(w, 202, map[string]any{"accepted": true})
	})
	http.HandleFunc("/stats", func(w http.ResponseWriter, r *http.Request) {
		mu.RLock()
		value := map[string]any{"schema_version": 1, "implementation": "go", "version": "2", "data_loaded": loaded, "data_bytes": allocated, "data_target_bytes": total, "data_pattern": pattern, "data_seed": seed, "data_crc32": checksum, "memory_mode": "managed_heap", "work_requests": workCount.Load(), "cold_requests": coldCount.Load(), "runtime": runtime.Version(), "gomaxprocs": runtime.GOMAXPROCS(0)}
		if loaded {
			now := time.Now().UnixNano()
			cold120, cold300 := 0, 0
			for i := range lastAccess {
				age := now - lastAccess[i].Load()
				if age >= int64(120*time.Second) {
					cold120++
				}
				if age >= int64(300*time.Second) {
					cold300++
				}
			}
			value["uptime_since_loaded_seconds"] = float64(now-loadedAt) / 1e9
			value["page_count"] = len(lastAccess)
			value["cold_pages_120s"] = cold120
			value["cold_pages_300s"] = cold300
		}
		value["hot_percent"] = hotPercent
		value["hot_pages_per_request"] = hotTouches
		value["cold_pages_per_request"] = coldTouches
		value["hot_page_accesses"] = hotPageCount.Load()
		value["cold_page_accesses"] = coldPageCount.Load()
		value["probability_algorithm"] = "splitmix64-counter-v1"
		mu.RUnlock()
		reply(w, 200, value)
	})
	http.HandleFunc("/work", func(w http.ResponseWriter, r *http.Request) {
		rate := 0.0
		var err error
		if r.URL.Query().Get("coldRate") != "" {
			rate, err = strconv.ParseFloat(r.URL.Query().Get("coldRate"), 64)
		}
		if err != nil || math.IsNaN(rate) || math.IsInf(rate, 0) || rate < 0 || rate > 1 {
			reply(w, 400, map[string]any{"ok": false})
			return
		}
		seq := workCount.Add(1)
		hash := random(seq ^ seed)
		for i := int64(0); i < iterations; i++ {
			hash = random(hash + uint64(i) + 1)
		}
		touchedCold := false
		mu.RLock()
		if loaded && len(chunks) > 0 {
			pages := uint64(len(lastAccess))
			hotPages := pages * uint64(hotPercent) / 100
			for i := int64(0); i < hotTouches && hotPages > 0; i++ {
				hash = accessPage(((seq-1)*uint64(hotTouches)+uint64(i))%hotPages, hash)
				hotPageCount.Add(1)
			}
			if hotPages < pages && float64(mix(seq^seed)>>11)/9007199254740992.0 < rate {
				for i := int64(0); i < coldTouches; i++ {
					page := hotPages + mix(seq^seed^mix(uint64(i)+0xd1b54a32d192ed03))%(pages-hotPages)
					hash = accessPage(page, hash)
					coldPageCount.Add(1)
				}
				touchedCold = coldTouches > 0
				coldCount.Add(1)
			}
		}
		mu.RUnlock()
		reply(w, 200, map[string]any{"ok": true, "hash": fmt.Sprint(hash), "touched_cold": touchedCold})
	})
	log.Fatal(http.ListenAndServe(":"+env("PORT", "8080"), nil))
}
