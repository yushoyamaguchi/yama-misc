#!/bin/bash
cd "$(dirname "$0")"
python3 gen.py && sudo containerlab -t lab.yaml deploy
