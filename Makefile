.PHONY: build test lint check validate-plans validate-suites
build:
	bash scripts/build-workloads.sh
test:
	cd workload/key-lookup && go test ./...
	python3 -m unittest discover -v
lint:
	ruff check compute_bench tests workload/custom
	ruff format --check compute_bench tests workload/custom
validate-plans:
	python3 -m compute_bench plan validate --spec config/plans/java.json
	python3 -m compute_bench plan validate --spec config/plans/go.json
	python3 -m compute_bench plan validate --spec config/plans/custom-http.json
	python3 -m compute_bench plan validate --spec config/plans/custom-command.json
	python3 -m compute_bench plan validate --spec config/plans/java-heap-1g.json
	python3 -m compute_bench plan validate --spec config/plans/go-heap-1g.json
	python3 -m compute_bench plan validate --spec config/plans/go-key-lookup.json
validate-suites:
	python3 -m compute_bench suite validate --spec config/suites/heap-1g.json
check: build validate-plans validate-suites test