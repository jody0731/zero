"""What only the evals use: ZERO itself never imports it.

Only the evals' server (eval_host.py) loads it, so a ZERO shipped to another
machine leaves dev/ out; dev/tests/test_layers.py keeps every shipping module
from importing it.
"""
