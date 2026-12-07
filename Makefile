# freedeckCY 开发/打包快捷入口
#
# 常用：
#   make runtime                 # 下载本机架构运行所需的 aria2/7z/node 到 defaults/runtime
#   make runtime ARCH=all        # 同时下载 x86_64 与 aarch64
#   make runtime RUNTIME_ONLY=aria2,7z   # 只下 aria2+7z（不下载 node，P1.4 无 node 构建用）
#   make package                 # 生成 dist-artifacts/freedeckCY-v<version>.zip
#   make package PACKAGE_ARGS=--build-ui
#   make package RUNTIME_ONLY=aria2,7z   # 打不含 node 的 zip（默认仍包含 node）
#   make test                    # 使用 .venv/bin/pytest 运行测试
#   make lint                    # 静态检查：ruff check . + mypy py_modules/task_center.py
#   make doctor                  # 环境诊断（只读）
#   make clean                   # 清理 dist-artifacts 与 Python 缓存
#
# 所有目标都从仓库根目录执行。

ROOT := $(patsubst %/,%,$(dir $(abspath $(lastword $(MAKEFILE_LIST)))))
SHELL := /bin/bash

# runtime 目标参数：ARCH 为空时由脚本按 uname -m 自动识别。
ARCH ?=
# 运行时组件白名单：留空 = 全部（aria2,7z,node，默认下载/打包行为不变）；
# 例：make runtime RUNTIME_ONLY=aria2,7z → 不下载 node；make package RUNTIME_ONLY=aria2,7z
# → zip 内不含 node（P1.4 起云存档上传/分享解析有纯 Python 实现，node 仅作回退）。
RUNTIME_ONLY ?=
RUNTIME_ONLY_FLAG := $(if $(RUNTIME_ONLY),--only "$(RUNTIME_ONLY)",)
RUNTIME_ARGS ?= $(if $(ARCH),--arch $(ARCH),)
# package 目标参数：例如 PACKAGE_ARGS=--build-ui 或 PACKAGE_ARGS="--out-dir /tmp/out"。
PACKAGE_ARGS ?=

PYTEST := $(ROOT)/.venv/bin/pytest
PYTHON ?= python3
REQUIREMENTS_DEV := requirements-dev.txt

.DEFAULT_GOAL := help
.PHONY: runtime catalog-json ludusavi-manifest package package-droiddeck test lint doctor cloud-smoke validate-catalog validate-submissions normalize-catalog clean help

help:
	@echo "freedeckCY 构建入口"
	@echo ""
	@echo "用法: make <target> [变量=值]"
	@echo ""
	@echo "目标:"
	@echo "  runtime    下载运行时到 defaults/runtime/（默认 aria2c/7zz/node；RUNTIME_ONLY 可只下部分组件）"
	@echo "  catalog-json  导出 NewFreedeck 兼容目录 JSON 到 catalog-json/（仓库内，可直接读）"
	@echo "  ludusavi-manifest  下载并转换 Ludusavi 存档清单到 defaults/ludusavi/"
	@echo "  validate-submissions  校验 submissions/*.json"
	@echo "  package    组装 Decky 插件 zip 到 dist-artifacts/freedeckCY-v<version>.zip（RUNTIME_ONLY 控制进包的运行时）"
	@echo "  package-droiddeck  组装 aarch64 包（DroidDeck/ARM 设备）到 ...-arm64.zip"
	@echo "  test       使用 .venv/bin/pytest 运行测试（未安装则提示安装 dev 依赖）"
	@echo "  lint       静态检查：ruff check . + mypy py_modules/task_center.py（需先装 dev 依赖）"
	@echo "  doctor     环境诊断：运行时/Steam/state/日志/端口/网络（只读）"
	@echo "  cloud-smoke 纯 Python/Node 云上传真机冒烟（需要 FREEDECKCY_COOKIE；见 docs/CLOUD_SMOKE.md）"
	@echo "  validate-catalog  目录 CSV 体检（重复/非法链接/分类混平台名等）"
	@echo "  normalize-catalog 清洗目录 categories 字段"
	@echo "  clean      删除 dist-artifacts/ 与 __pycache__/*.pyc（默认保留 defaults/runtime）"
	@echo "  help       显示本帮助"
	@echo ""
	@echo "变量:"
	@echo "  ARCH=x86_64|aarch64|all   runtime 目标的目标架构（默认按本机自动识别）"
	@echo "  RUNTIME_ONLY=aria2,7z     只准备/打包这些运行时组件（留空=全部 aria2,7z,node，默认行为不变）"
	@echo "  RUNTIME_ARGS=\"...\"       透传给 scripts/fetch_runtime.sh 的额外参数（如 --dry-run）"
	@echo "  PACKAGE_ARGS=\"...\"       透传给 scripts/package.sh 的额外参数，如 --build-ui"
	@echo "  CLEAN_RUNTIME=1          clean 时一并删除 defaults/runtime/"
	@echo ""
	@echo "示例:"
	@echo "  make runtime"
	@echo "  make runtime ARCH=all"
	@echo "  make runtime RUNTIME_ONLY=aria2,7z     # 不下载 node（无 node 构建）"
	@echo "  make package"
	@echo "  make package PACKAGE_ARGS=--build-ui"
	@echo "  make package RUNTIME_ONLY=aria2,7z     # zip 内不含 node（默认仍包含）"
	@echo "  make test"
	@echo "  make lint"
	@echo "  make clean CLEAN_RUNTIME=1"

runtime:
	@cd "$(ROOT)" && RUNTIME_ONLY="$(RUNTIME_ONLY)" bash scripts/fetch_runtime.sh $(RUNTIME_ARGS) $(RUNTIME_ONLY_FLAG)

catalog-json:
	@cd "$(ROOT)" && python3 scripts/export_remote_catalog.py

ludusavi-manifest:
	@cd "$(ROOT)" && python3 scripts/fetch_ludusavi_manifest.py

package:
	@cd "$(ROOT)" && RUNTIME_ONLY="$(RUNTIME_ONLY)" bash scripts/package.sh $(PACKAGE_ARGS)

package-droiddeck:
	@cd "$(ROOT)" && PACKAGE_ARCH=aarch64 RUNTIME_ONLY="$(RUNTIME_ONLY)" bash scripts/package.sh $(PACKAGE_ARGS)

doctor:
	@cd "$(ROOT)" && bash scripts/doctor.sh

cloud-smoke:
	@cd "$(ROOT)" && $(PYTHON) scripts/cloud_smoke.py --help

validate-catalog:
	@cd "$(ROOT)" && python3 scripts/validate_catalog.py defaults/tianyi_catalog/freedeckcy_catalog.csv --cover-index defaults/tianyi_catalog/cover_index.csv --strict

normalize-catalog:
	@cd "$(ROOT)" && python3 scripts/normalize_catalog_categories.py defaults/tianyi_catalog/freedeckcy_catalog.csv

check-ui:
	@cd "$(ROOT)" || exit 1; \
	node scripts/check-ui-scope.mjs

test:
	@cd "$(ROOT)" || exit 1; \
	if [ -x "$(PYTEST)" ]; then \
		echo ">>> .venv/bin/pytest -q"; \
		"$(PYTEST)" -q; \
	else \
		echo "未找到 $(PYTEST)"; \
		echo "请先安装开发依赖："; \
		echo "  python3 -m venv .venv"; \
		echo "  .venv/bin/python -m pip install -r $(REQUIREMENTS_DEV)"; \
		exit 1; \
	fi

lint:
	@cd "$(ROOT)" || exit 1; \
	if [ -x "$(ROOT)/.venv/bin/ruff" ]; then \
		echo ">>> .venv/bin/ruff check .（高置信度规则，配置见 pyproject.toml）"; \
		"$(ROOT)/.venv/bin/ruff" check .; \
		echo ">>> .venv/bin/python -m mypy py_modules/task_center.py py_modules/service_common.py（仅白名单模块）"; \
		"$(ROOT)/.venv/bin/python" -m mypy py_modules/task_center.py py_modules/service_common.py; \
	else \
		echo "未找到 $(ROOT)/.venv/bin/ruff"; \
		echo "请先安装开发依赖："; \
		echo "  python3 -m venv .venv"; \
		echo "  .venv/bin/python -m pip install -r $(REQUIREMENTS_DEV)"; \
		exit 1; \
	fi

clean:
	@echo ">>> 清理 dist-artifacts/ 与 Python 缓存"
	@rm -rf "$(ROOT)/dist-artifacts"
	@find "$(ROOT)" -type d -name '__pycache__' -prune -exec rm -rf {} + 2>/dev/null || true
	@find "$(ROOT)" -type d -name '.pytest_cache' -prune -exec rm -rf {} + 2>/dev/null || true
	@find "$(ROOT)" -type f -name '*.pyc' -not -path '*/.git/*' -delete 2>/dev/null || true
	@if [ "$(CLEAN_RUNTIME)" = "1" ]; then \
		echo ">>> 删除 defaults/runtime/"; \
		rm -rf "$(ROOT)/defaults/runtime"; \
	else \
		echo ">>> 保留 defaults/runtime/（如需一并清理：make clean CLEAN_RUNTIME=1）"; \
	fi
	@echo ">>> 清理完成"

validate-submissions:
	@cd "$(ROOT)" && python3 scripts/validate_submissions.py
