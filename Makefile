PY=python3
BACKEND_DIR=backend
FRONTEND_DIR=frontend
MONITOR_BIND ?= 127.0.0.1
# 使用绝对路径，避免在子目录下写 ../.run 失败
RUN_DIR=$(CURDIR)/.run

.PHONY: venv install start stop clean status up down restart logs backend-log frontend-log urls health demo help

venv:
	mkdir -p $(RUN_DIR)
	[ -d $(BACKEND_DIR)/venv ] || $(PY) -m venv $(BACKEND_DIR)/venv

install: venv
	$(BACKEND_DIR)/venv/bin/pip install -r $(BACKEND_DIR)/requirements.txt

start:
	mkdir -p $(RUN_DIR)
	@test ! -f "$(RUN_DIR)/backend.pid" && test ! -f "$(RUN_DIR)/frontend.pid" || { echo "Run make stop before starting again"; exit 1; }
	( cd $(BACKEND_DIR) || exit 1; nohup ./venv/bin/uvicorn app:app --host "$(MONITOR_BIND)" --port 8000 > "$(RUN_DIR)/backend.log" 2>&1 & echo $$! > "$(RUN_DIR)/backend.pid" )
	( cd $(FRONTEND_DIR) || exit 1; nohup $(PY) -m http.server 8080 --bind 127.0.0.1 > "$(RUN_DIR)/frontend.log" 2>&1 & echo $$! > "$(RUN_DIR)/frontend.pid" )

up: install
	$(MAKE) start

down: stop

restart: stop
	$(MAKE) start

stop:
	@for SERVICE in backend frontend; do \
		PID_FILE="$(RUN_DIR)/$$SERVICE.pid"; \
		[ -f "$$PID_FILE" ] || continue; \
		PID=$$(cat "$$PID_FILE"); \
		case "$$PID" in ''|*[!0-9]*) echo "Invalid PID in $$PID_FILE"; exit 1;; esac; \
		if [ "$$(readlink "/proc/$$PID/cwd")" = "$(CURDIR)/$$SERVICE" ]; then \
			kill -TERM "$$PID" 2>/dev/null || true; \
			for TRY in 1 2 3 4 5; do \
				[ "$$(readlink "/proc/$$PID/cwd")" = "$(CURDIR)/$$SERVICE" ] || break; \
				sleep 1; \
			done; \
			[ "$$(readlink "/proc/$$PID/cwd")" != "$(CURDIR)/$$SERVICE" ] || exit 1; \
		fi; \
		rm -f "$$PID_FILE"; \
	done

clean:
	rm -rf $(RUN_DIR)
	find . -name '__pycache__' -type d -exec rm -rf {} +
	find . -name '*.pyc' -type f -delete

status:
	@echo "Backend:"; [ -f $(RUN_DIR)/backend.pid ] && ps -p `cat $(RUN_DIR)/backend.pid` || echo "not running"
	@echo "Frontend:"; [ -f $(RUN_DIR)/frontend.pid ] && ps -p `cat $(RUN_DIR)/frontend.pid` || echo "not running"
	@echo "Health:"; curl -s http://127.0.0.1:8000/api/health || echo "unreachable"
	@echo "Pgrep:"; pgrep -fa 'uvicorn|http.server' || true
	@echo "Ports:"; ss -lntp | awk 'NR==1 || /:(8000|8080)\b/' || true

urls:
	@echo "Backend: http://127.0.0.1:8000"
	@echo "Frontend: http://127.0.0.1:8080"

backend-log:
	@[ -f $(RUN_DIR)/backend.log ] && tail -n 100 $(RUN_DIR)/backend.log || echo "no backend.log"

frontend-log:
	@[ -f $(RUN_DIR)/frontend.log ] && tail -n 100 $(RUN_DIR)/frontend.log || echo "no frontend.log"

logs:
	@echo "== backend.log =="; [ -f $(RUN_DIR)/backend.log ] && tail -n 50 $(RUN_DIR)/backend.log || echo "no backend.log"
	@echo "== frontend.log =="; [ -f $(RUN_DIR)/frontend.log ] && tail -n 50 $(RUN_DIR)/frontend.log || echo "no frontend.log"

health:
	curl -s http://127.0.0.1:8000/api/health

demo:
	@echo "--- /api/health ---"; curl -s http://127.0.0.1:8000/api/health
	@echo "\n--- /api/rules ---"; curl -s http://127.0.0.1:8000/api/rules
	@echo "\n--- /api/data ---"; curl -s http://127.0.0.1:8000/api/data | head -c 500; echo "..."
	@echo "\n--- /api/metrics ---"; curl -s http://127.0.0.1:8000/api/metrics
	@echo "\n--- /api/top?count=5&by=cpu ---"; curl -s "http://127.0.0.1:8000/api/top?count=5&by=cpu"
	@echo "\n--- /api/events?limit=5 ---"; curl -s "http://127.0.0.1:8000/api/events?limit=5"

help:
	@echo "Targets: venv install start stop clean status up down restart urls logs backend-log frontend-log health demo"
