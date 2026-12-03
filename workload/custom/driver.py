"""Executable adapter example; replace http_load with an existing tool invocation."""

import argparse
from compute_bench.common import load, write
from compute_bench.drivers import http_load

parser = argparse.ArgumentParser()
parser.add_argument("--input", required=True)
parser.add_argument("--output", required=True)
args = parser.parse_args()
request = load(args.input)
result = http_load(request["targets"], request["request"], **request["settings"])
write(args.output, result)
