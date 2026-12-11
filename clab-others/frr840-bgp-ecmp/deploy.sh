#!/bin/bash
cd "$(dirname "$0")"
sudo containerlab -t lab.yaml deploy
