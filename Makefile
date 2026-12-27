PY ?= python
OPTS = $(foreach v,STAGE N MAX_ROWS RUNS DURATION VUS,$(if $($v),$v=$($v)))

.PHONY: up seed bench clean
up seed bench clean:
	$(PY) bench.py $@ $(OPTS)
