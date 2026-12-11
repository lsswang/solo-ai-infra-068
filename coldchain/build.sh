#!/bin/bash
# 从零编译前缀聚合内核
set -e
cd "$(dirname "$0")"
g++ -O3 -std=c++17 -march=native -fPIC -shared kernel.cpp -o libkprefix.so
echo "built libkprefix.so"
