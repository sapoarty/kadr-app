#!/bin/zsh
set -e
cd "$(dirname "$0")"
swiftc -O -framework Vision -framework CoreGraphics -framework ImageIO -framework CoreML -o phototriage src/main.swift src/composition.swift
swiftc -O -framework ImageCaptureCore -o iphone_bridge src/iphone_bridge.swift
