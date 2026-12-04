import com.sun.net.httpserver.HttpExchange;
import com.sun.net.httpserver.HttpServer;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicLong;
import java.util.concurrent.atomic.AtomicLongArray;
import java.util.zip.CRC32;

/** Fully written, retained heap data. OS metrics are collected by the framework. */
public final class ComputeWorkload {
    static final long TOTAL = number("DATA_BYTES", 64L * 1024 * 1024);
    static final long SEED = number("DATA_SEED", 1);
    static final long ITERATIONS = number("WORK_ITERATIONS", 2048);
    static final String PATTERN = System.getenv().getOrDefault("DATA_PATTERN", "template");
    static final byte[] TEMPLATE = "compute-bench-reference-data-0123456789abcdef".getBytes(StandardCharsets.UTF_8);
    static final List<byte[]> CHUNKS = new ArrayList<>();
    static final AtomicLong WORK = new AtomicLong(), COLD = new AtomicLong();
    static final long HOT_PERCENT = number("HOT_PERCENT", 65);
    static final long HOT_TOUCHES = number("HOT_PAGES_PER_REQUEST", 16);
    static final long COLD_TOUCHES = number("COLD_PAGES_PER_REQUEST", 32);
    static final AtomicLong HOT_ACCESSES = new AtomicLong(), COLD_ACCESSES = new AtomicLong();
    static volatile AtomicLongArray lastAccess;
    static volatile long loadedAt;
    static volatile boolean loaded, preparing;
    static volatile long allocated, checksum;

    static final int CACHE_RECORD_LENGTH = 256;
    static final byte[] CACHE_RECORD = cacheRecordTemplate();
    static final byte[] HEX = "0123456789abcdef".getBytes(StandardCharsets.US_ASCII);

    static byte[] cacheRecordTemplate() {
        byte[] fields = ("id=0000000000000000|schema=inventory.v3|tenant=sample|status=available|"
            + "region=ap-guangzhou|class=standard|currency=CNY|source=replica|"
            + "retention=long-lived|updated_at=2026-12-01T08:00:00Z|")
            .getBytes(StandardCharsets.US_ASCII);
        byte[] record = new byte[CACHE_RECORD_LENGTH];
        for (int i = 0; i < record.length; i++) record[i] = fields[i % fields.length];
        return record;
    }

    static void populateCacheRecords(byte[] data, long offset) {
        for (int start = 0; start < data.length; start += CACHE_RECORD_LENGTH) {
            int length = Math.min(CACHE_RECORD_LENGTH, data.length - start);
            System.arraycopy(CACHE_RECORD, 0, data, start, length);
            long identity = mix(SEED ^ ((offset + start) / CACHE_RECORD_LENGTH));
            for (int i = 0; i < 16 && i + 3 < length; i++) {
                data[start + 3 + i] = HEX[(int)(identity & 15)];
                identity >>>= 4;
            }
        }
    }

    static long number(String name, long fallback) {
        long value = Long.parseLong(System.getenv().getOrDefault(name, Long.toString(fallback)));
        if (value < 0) throw new IllegalArgumentException(name);
        return value;
    }
    static long random(long x) { x ^= x << 13; x ^= x >>> 7; x ^= x << 17; return x; }
    static long mix(long x) {
        x += 0x9e3779b97f4a7c15L;
        x = (x ^ (x >>> 30)) * 0xbf58476d1ce4e5b9L;
        x = (x ^ (x >>> 27)) * 0x94d049bb133111ebL;
        return x ^ (x >>> 31);
    }
    static long accessPage(long page, long hash) {
        long offset = page * 4096;
        byte[] data = CHUNKS.get((int)(offset / (8L*1024*1024)));
        int value = data[(int)(offset % (8L*1024*1024))] & 255;
        lastAccess.set((int)page, System.nanoTime());
        return hash ^ value;
    }
    static String accessStats() {
        long cold120 = 0, cold300 = 0, now = System.nanoTime();
        AtomicLongArray access = lastAccess;
        if (loaded && access != null) for (int i=0; i<access.length(); i++) {
            long age = now - access.get(i);
            if (age >= 120000000000L) cold120++;
            if (age >= 300000000000L) cold300++;
        }
        return ",\"probability_algorithm\":\"splitmix64-counter-v1\",\"hot_percent\":"+HOT_PERCENT+
            ",\"hot_pages_per_request\":"+HOT_TOUCHES+",\"cold_pages_per_request\":"+COLD_TOUCHES+
            ",\"hot_page_accesses\":"+HOT_ACCESSES.get()+",\"cold_page_accesses\":"+COLD_ACCESSES.get()+
            ",\"page_count\":"+(access == null ? 0 : access.length())+
            ",\"uptime_since_loaded_seconds\":"+(loaded ? (now-loadedAt)/1e9 : 0)+
            ",\"cold_pages_120s\":"+cold120+",\"cold_pages_300s\":"+cold300;
    }
    static void reply(HttpExchange ex, int code, String text) throws java.io.IOException {
        byte[] data = text.getBytes(StandardCharsets.UTF_8);
        ex.getResponseHeaders().set("Content-Type", "application/json");
        ex.sendResponseHeaders(code, data.length);
        try (java.io.OutputStream stream = ex.getResponseBody()) { stream.write(data); }
    }
    static synchronized boolean start() {
        if (preparing || loaded) return false;
        preparing = true;
        Thread worker = new Thread(() -> {
            lastAccess = new AtomicLongArray((int)((TOTAL+4095)/4096));
            CRC32 crc = new CRC32();
            long rng = SEED == 0 ? 1 : SEED;
            for (long offset = 0; offset < TOTAL;) {
                byte[] data = new byte[(int)Math.min(8L * 1024 * 1024, TOTAL - offset)];
                if ("cache-records".equals(PATTERN)) {
                    populateCacheRecords(data, offset);
                } else {
                    for (int i = 0; i < data.length; i++) {
                        if ("records".equals(PATTERN)) {
                            long absolute = offset+i;
                            data[i] = absolute%256 < 128 ? TEMPLATE[(int)(absolute%TEMPLATE.length)] :
                                (byte)(mix(SEED ^ (absolute/8)) >>> ((absolute%8)*8));
                        }
                        else if ("random".equals(PATTERN)) { rng = random(rng); data[i] = (byte)rng; }
                        else if ("zero".equals(PATTERN)) data[i] = (byte)(((offset + i) % 4096 == 0) ? 1 : 0);
                        else data[i] = TEMPLATE[(int)((offset + i) % TEMPLATE.length)];
                    }
                }
                crc.update(data);
                synchronized (CHUNKS) { CHUNKS.add(data); }
                allocated += data.length;
                offset += data.length;
            }
            loadedAt = System.nanoTime();
            for (int i=0; i<lastAccess.length(); i++) lastAccess.set(i, loadedAt);
            checksum = crc.getValue(); loaded = true; preparing = false;
        }, "data-prepare");
        worker.setDaemon(true); worker.start(); return true;
    }
    static void reread(HttpExchange ex) throws java.io.IOException {
        if (!"POST".equals(ex.getRequestMethod())) { reply(ex, 405, "{}"); return; }
        if (!loaded) { reply(ex, 409, "{}"); return; }
        CRC32 crc = new CRC32();
        long bytes = 0;
        synchronized (CHUNKS) {
            for (byte[] chunk : CHUNKS) {
                crc.update(chunk);
                bytes += chunk.length;
            }
        }
        boolean ok = bytes == TOTAL && crc.getValue() == checksum;
        reply(ex, ok ? 200 : 409, "{\"ok\":" + ok + ",\"bytes_read\":" + bytes
            + ",\"initial_crc32\":" + checksum + ",\"reread_crc32\":" + crc.getValue() + "}");
    }
    public static void main(String[] args) throws Exception {
        if (TOTAL <= 0 || !("cache-records".equals(PATTERN) || "records".equals(PATTERN) || "random".equals(PATTERN) || "zero".equals(PATTERN) || "template".equals(PATTERN))) throw new IllegalArgumentException("data configuration");
        if (HOT_PERCENT > 100 || HOT_TOUCHES > 1024 || COLD_TOUCHES > 1024) throw new IllegalArgumentException("access configuration");
        HttpServer server = HttpServer.create(new InetSocketAddress((int)number("PORT", 8080)), 128);
        server.setExecutor(Executors.newFixedThreadPool((int)number("SERVER_THREADS", 16)));
        server.createContext("/cold/reread", ComputeWorkload::reread);
        server.createContext("/health", ex -> reply(ex, 200, "{\"ok\":true,\"implementation\":\"java\",\"version\":\"2\"}"));
        server.createContext("/cold/allocate", ex -> {
            if (!"POST".equals(ex.getRequestMethod())) { reply(ex,405,"{\"accepted\":false}"); return; }
            boolean accepted = start(); reply(ex,accepted ? 202 : 409,"{\"accepted\":"+accepted+"}");
        });
        server.createContext("/stats", ex -> reply(ex,200,"{\"schema_version\":1,\"implementation\":\"java\",\"version\":\"2\",\"data_loaded\":"+loaded+",\"data_bytes\":"+allocated+",\"data_target_bytes\":"+TOTAL+",\"data_pattern\":\""+PATTERN+"\",\"data_seed\":"+SEED+",\"data_crc32\":"+checksum+",\"memory_mode\":\"managed_heap\",\"work_requests\":"+WORK.get()+",\"cold_requests\":"+COLD.get()+",\"runtime\":\""+System.getProperty("java.version")+"\""+accessStats()+"}"));
        server.createContext("/work", ex -> {
            try {
                double rate = 0;
                String query = ex.getRequestURI().getRawQuery();
                if (query != null) for (String pair : query.split("&")) if (pair.startsWith("coldRate=")) rate = Double.parseDouble(pair.substring(9));
                if (!Double.isFinite(rate) || rate < 0 || rate > 1) { reply(ex,400,"{\"ok\":false}"); return; }
                long seq = WORK.incrementAndGet(), hash = random(seq ^ SEED);
                for (long i = 0; i < ITERATIONS; i++) hash = random(hash + i + 1);
                boolean touchedCold = false;
                if (loaded) {
                    synchronized (CHUNKS) {
                        long pages = lastAccess.length(), hotPages = pages*HOT_PERCENT/100;
                        for (long i=0; i<HOT_TOUCHES && hotPages>0; i++) {
                            hash = accessPage(Long.remainderUnsigned((seq-1)*HOT_TOUCHES+i, hotPages), hash);
                            HOT_ACCESSES.incrementAndGet();
                        }
                        if (hotPages<pages && (mix(seq ^ SEED) >>> 11)/9007199254740992.0 < rate) {
                            for (long i=0; i<COLD_TOUCHES; i++) {
                                long page = hotPages + Long.remainderUnsigned(mix(seq ^ SEED ^ mix(i+0xd1b54a32d192ed03L)), pages-hotPages);
                                hash = accessPage(page, hash);
                                COLD_ACCESSES.incrementAndGet();
                            }
                            touchedCold = COLD_TOUCHES > 0;
                            COLD.incrementAndGet();
                        }
                    }
                }
                reply(ex,200,"{\"ok\":true,\"hash\":\""+Long.toUnsignedString(hash)+"\",\"touched_cold\":"+touchedCold+"}");
            } catch (RuntimeException error) { reply(ex,400,"{\"ok\":false}"); }
        });
        server.start();
    }
}
