help:
	@echo "Available commands:"
	@echo "  run   - Run Home Assistant with the custom components"

install:
	uv sync --group dev

link:
	mkdir -p ./config
	ln -fsn $(PWD)/custom_components ./config/custom_components

run: link
	uv run hass -c ./config
