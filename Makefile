PY ?= python
OPTS = $(foreach v,STAGE N MAX_ROWS RUNS DURATION VUS POOL LRU FLUSH_MS DIST SCENARIOS,$(if $($v),$v=$($v)))

.PHONY: up seed run bench report clean
up seed run bench report clean:
	$(PY) bench.py $@ $(OPTS)
