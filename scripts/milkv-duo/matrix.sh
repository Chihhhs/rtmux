#!/bin/sh
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
#
# Run every applicable cell of metrics.tsv on the board; see matrix.py --help.
exec python3 "$(dirname "$0")/matrix.py" "$@"
